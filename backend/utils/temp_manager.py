import os
import time
import asyncio
import logging
import tempfile

logger = logging.getLogger("zauq.temp_manager")


class TempFileManager:
    def __init__(self, max_age_seconds: int = 300):
        self.max_age_seconds = max_age_seconds
        self.tracked_files: set[str] = set()
        self._temp_dir: str | None = None

    def get_temp_dir(self) -> str:
        """Return a dedicated private (0700) temporary directory for media files."""
        if not self._temp_dir or not os.path.isdir(self._temp_dir):
            self._temp_dir = tempfile.mkdtemp(prefix="zauq_media_")
            try:
                os.chmod(self._temp_dir, 0o700)
            except OSError:
                pass
        return self._temp_dir

    def _is_safe_managed_path(self, filepath: str) -> bool:
        if not filepath or os.path.islink(filepath):
            return False
        try:
            abs_file = os.path.realpath(filepath)
            abs_dir = os.path.realpath(self.get_temp_dir())
            return os.path.commonpath([abs_dir, abs_file]) == abs_dir and os.path.isfile(abs_file)
        except Exception:
            return False

    def register(self, filepath: str) -> None:
        if filepath and os.path.exists(filepath) and not os.path.islink(filepath):
            if self._is_safe_managed_path(filepath):
                self.tracked_files.add(filepath)
            else:
                logger.warning("Refused to register unmanaged temp path outside Zauq media dir.")

    async def _remove_file(self, filepath: str) -> bool:
        def _do_remove() -> bool:
            if not os.path.exists(filepath):
                return True
            if os.path.islink(filepath):
                return True
            os.remove(filepath)
            return True

        try:
            return await asyncio.to_thread(_do_remove)
        except Exception as e:
            logger.warning(f"Failed to clean up temp file {filepath}: {e}")
            return False

    async def cleanup_loop(self, interval_seconds: int = 60):
        try:
            while True:
                await asyncio.sleep(interval_seconds)
                now = time.time()
                to_remove: set[str] = set()
                for filepath in list(self.tracked_files):
                    try:
                        exists = await asyncio.to_thread(os.path.exists, filepath)
                        if not exists:
                            to_remove.add(filepath)
                            continue
                        mtime = await asyncio.to_thread(os.path.getmtime, filepath)
                        if now - mtime > self.max_age_seconds:
                            if await self._remove_file(filepath):
                                logger.info(f"Cleaned up temp file: {filepath}")
                                to_remove.add(filepath)
                    except Exception as e:
                        logger.error(f"Error inspecting temp file {filepath}: {e}")
                self.tracked_files -= to_remove
        except asyncio.CancelledError:
            # Best-effort cleanup of remaining tracked files on graceful shutdown
            for filepath in list(self.tracked_files):
                if await self._remove_file(filepath):
                    self.tracked_files.discard(filepath)
            raise


temp_file_manager = TempFileManager()
