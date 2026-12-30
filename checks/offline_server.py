"""Run an isolated studio with synthetic Streamlink input and no platform chat."""
import sys

if __name__ == "__main__":
    # This file is copied next to server.py by api.sh, never shipped with the app.
    import clip_watcher
    import server

    server._ensure_shared_live_checker = lambda: None
    server.TwitchIRCListener.start = lambda self: None
    clip_watcher.find_streamlink_base_cmd = lambda: [sys.executable, "test_source.py"]
    server.main()
