"""エントリポイント。

config/.env 読込 → QApplication + qasync ループ起動 → Engine を結線 →
トレイ常駐(`--headless` なら GUI なしで受信と Discord 送信だけを行う)。GUI(Qt)と受信/IPC(asyncio)は qasync により単一ループ・単一
スレッドで同居する。GUI コールバックからの状態変更は asyncio.ensure_future で
同じループに委譲する(SourceRegistry の競合を避ける)。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable

from config.store import ConfigStore, Secrets

if TYPE_CHECKING:
    from core.engine import Engine

logger = logging.getLogger(__name__)


def _schedule(coro: Awaitable[Any]) -> "asyncio.Task[Any]":
    """GUI コールバックから engine のコルーチンを現在のループへ投入する。"""
    return asyncio.ensure_future(coro)


def _resource_path(relative: str) -> Path:
    """同梱リソース(assets/等)のパスを解決する。

    PyInstaller(onedir/onefile)で frozen された場合は sys._MEIPASS 基準、
    通常実行時はこのファイルのあるディレクトリ基準。config.json/.env は
    ユーザー編集用としてカレントディレクトリ基準のままここでは扱わない。
    """
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative


def _ensure_log_streams() -> None:
    """windowed(console=False)な PyInstaller exe では sys.stdout/stderr が None になる。

    logging が None.write() で例外を出すと、終了処理中の asyncio タスクが
    そこで死んで loop.stop() まで到達できず、アプリが終了しなくなる。
    None の場合のみログファイルへ差し替える(通常実行/devでは何もしない)。
    """
    if sys.stderr is not None and sys.stdout is not None:
        return
    log_file = open(Path("app.log"), "a", encoding="utf-8")
    sys.stdout = sys.stdout or log_file
    sys.stderr = sys.stderr or log_file


def _load_secrets() -> Secrets:
    """設定画面の保存先と同じカレントの .env を優先して読む。"""
    env_path = Path(".env")
    return Secrets.load(env_path if env_path.exists() else None)


async def _serve_headless(engine: "Engine") -> None:
    """SIGINT/SIGTERM を受けるまで Engine を動かし、表示を消してから終了する。"""
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows の asyncio は未対応
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        await engine.start()
        await stop.wait()
    finally:
        await engine.stop()


def _run_headless() -> int:
    from core.engine import Engine

    store = ConfigStore(Path("config.json"))
    config = store.load()
    secrets = _load_secrets()
    missing = [
        name
        for name, value in (
            ("DISCORD_CLIENT_ID", secrets.discord_client_id),
            ("BRIDGE_TOKEN", secrets.bridge_token),
        )
        if not value
    ]
    if missing:
        logger.error(".env に %s を設定してください。", " / ".join(missing))
        return 2

    async def _main() -> None:
        await _serve_headless(Engine(config, secrets, store=store, env_path=Path(".env")))

    try:
        asyncio.run(_main())
    except OSError:  # 待ち受け失敗の詳細は Engine が記録済み
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    _ensure_log_streams()
    logging.basicConfig(level=logging.INFO)

    if "--headless" in (argv if argv is not None else sys.argv):
        return _run_headless()

    # 重い GUI/非同期依存は main 内で遅延 import(テストや headless 解析を妨げない)。
    import qasync
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication, QSystemTrayIcon

    from core.engine import Engine
    from gui.config_window import ConfigWindow
    from gui.tray import Tray

    store = ConfigStore(Path("config.json"))
    config = store.load()
    secrets = _load_secrets()

    app = QApplication(argv if argv is not None else sys.argv)
    app.setApplicationName("Wara's-discordRPC")
    app.setQuitOnLastWindowClosed(False)  # ウィンドウを閉じてもトレイ常駐を続ける

    # 初回(Application ID 未設定)はセットアップウィザードで接続情報を入力させる。
    if not secrets.discord_client_id:
        from gui.setup_wizard import SetupWizard

        wizard = SetupWizard()
        if wizard.exec():
            vals = wizard.values()
            Secrets.save(
                Path(".env"),
                bridge_token=vals["bridge_token"],
                discord_client_id=vals["client_id"],
            )
            config["network_mode"] = vals["network_mode"]
            store.save(config)
            secrets = _load_secrets()
        else:
            logger.warning("初期設定がキャンセルされました。設定タブから後で設定できます。")

    loop = qasync.QEventLoop(app)
    asyncio.set_event_loop(loop)

    engine = Engine(config, secrets, store=store, env_path=Path(".env"))
    window = ConfigWindow(engine, _schedule)

    def open_settings() -> None:
        window.show()
        window.raise_()
        window.activateWindow()

    def quit_app() -> None:
        async def _shutdown() -> None:
            await engine.stop()
            loop.stop()

        asyncio.ensure_future(_shutdown())

    if not QSystemTrayIcon.isSystemTrayAvailable():
        # ダイアログを出すと閉じるまで受信サーバが起動しない。Linux ではトレイの起動が
        # 後になることもあるため、記録だけして続行する。
        logger.warning("システムトレイが利用できません。トレイなしで動かす場合は --headless を使ってください。")

    icon_path = _resource_path("assets/tray_icon.png")
    icon = QIcon(str(icon_path)) if icon_path.exists() else None
    if icon is not None:
        app.setWindowIcon(icon)
        window.setWindowIcon(icon)
    tray = Tray(engine, on_open_settings=open_settings, on_quit=quit_app, icon=icon, parent=window)
    tray.show()

    # Windows では SIGINT のハンドラ設定が一部制限されるため握りつぶす。
    with contextlib.suppress(ValueError, RuntimeError, AttributeError):
        signal.signal(signal.SIGINT, lambda *_: quit_app())
        signal.signal(signal.SIGTERM, lambda *_: quit_app())

    with loop:
        loop.create_task(engine.start())
        loop.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
