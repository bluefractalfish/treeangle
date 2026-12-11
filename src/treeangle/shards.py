"""stream complete tile families into numbered webdataset tar files."""

import tarfile


def _padded(size, block):
    return ((size + block - 1) // block) * block


def _write_members(stream, entries):
    with tarfile.open(fileobj=stream, mode="w:", format=tarfile.PAX_FORMAT) as archive:
        for info, path in entries:
            with path.open("rb") as source:
                archive.addfile(info, source)
        end = archive.offset
    stream.truncate()
    stream.flush()
    return end


class ShardWriter:
    def __init__(self, directory, target_bytes):
        self.directory = directory
        self.target_bytes = target_bytes
        self.number = -1
        self.offset = 0

    def write_family(self, members, staging):
        entries = []
        size = 0
        for name, path in members:
            info = tarfile.TarInfo(name)
            info.size = path.stat().st_size
            entries.append((info, path))
            size += len(info.tobuf(format=tarfile.PAX_FORMAT)) + _padded(info.size, tarfile.BLOCKSIZE)

        total = _padded(self.offset + size + 2 * tarfile.BLOCKSIZE, tarfile.RECORDSIZE)
        fresh = self.number < 0 or total > self.target_bytes
        number = self.number + 1 if fresh else self.number
        destination = self.directory / f"shard-{number:06d}.tar"
        if fresh:
            temporary = staging / "next-shard.tar"
            with temporary.open("xb") as stream:
                end = _write_members(stream, entries)
            temporary.replace(destination)
        else:
            with destination.open("r+b") as stream:
                # replace the previous end-of-archive blocks with the next family
                stream.seek(self.offset)
                try:
                    end = _write_members(stream, entries)
                except Exception:
                    stream.seek(self.offset)
                    stream.truncate()
                    _write_members(stream, ())
                    raise

        self.number, self.offset = number, end
        return destination
