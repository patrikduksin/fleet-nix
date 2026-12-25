"""Releasable disk headroom on the filesystem holding the T3 database."""

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

MIB = 1024**2


class Reserve:
    def __init__(self, path, size, low):
        self.path = path
        self.size = size
        self.low = low
        self.file = None

    def close(self):
        if self.file is not None:
            self.file.close()
            self.file = None

    def check(self, free):
        if self.file is not None and free < self.low:
            self.close()
        elif self.file is None and free >= self.size + self.low * 2:
            # An unnamed inode cannot collide with user data or survive a service
            # stop, crash or rollback. Sparse files would not reserve disk blocks.
            f = tempfile.TemporaryFile(dir=self.path)  # noqa: SIM115 - held until pressure or process exit
            try:
                os.posix_fallocate(f.fileno(), 0, self.size)
                if os.fstat(f.fileno()).st_blocks * 512 < self.size:
                    raise OSError("filesystem failed to allocate real blocks")
            except OSError:
                f.close()
                raise
            self.file = f
        return "armed" if self.file else "released"


def main():
    directory = Path.home() / ".t3/userdata"
    state = Path(os.environ["RUNTIME_DIRECTORY"]) / "state"
    reserve = Reserve(directory, int(sys.argv[1]) * MIB, int(sys.argv[2]) * MIB)
    previous = None
    while True:
        try:
            result = reserve.check(shutil.disk_usage(directory).free)
        except OSError as exc:
            reserve.close()
            result = f"unavailable: {exc}"
        if result != previous:
            state.write_text(result + "\n")
            print("T3 disk reserve", result, flush=True)
            previous = result
        time.sleep(5)


if __name__ == "__main__":
    main()
