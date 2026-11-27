"""
Convert existing unsharded Zarr v3 analysis arrays (data.zarr/{psr,mask,collagen}
written by older decon_seg_zarr.py runs) into sharded Zarr v3 arrays in place.

Why: unsharded outputs are one file per 1024^2 chunk (~40k files per sample),
which makes copying to / reading from SMB shares (RFS, Ceph) crawl. Sharding
bundles e.g. 8x8 chunks into one file without changing chunking, codecs or
values.

Per array:
  1. Create <name>.reshard_tmp with identical shape/dtype/chunks/codecs/
     fill_value/attributes, plus shards.
  2. Copy shard-block by shard-block, reading each block back from disk and
     asserting it is bit-identical to the source.
  3. Swap: <name> -> <name>.unsharded_old, <name>.reshard_tmp -> <name>,
     carrying over non-zarr files (e.g. Snakemake's .snakemake_timestamp)
     and the directory mtime so Snakemake doesn't see outputs as changed.
  4. Delete <name>.unsharded_old (unless --keep-old).

Arrays that are already sharded are skipped, so the script is safe to re-run.

Usage:
  python python/reshard_zarr.py output/Dafni_human/*/data.zarr --workers 6
"""
import argparse
import os
import shutil
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed

import numpy as np
import zarr

ZARR_META = {"zarr.json", "c"}


def _shard_shape(chunks, shard_size):
    return tuple(-(-shard_size // c) * c for c in chunks)


def reshard_array(path, shard_size, keep_old=False):
    path = path.rstrip("/")
    tmp = path + ".reshard_tmp"
    old = path + ".unsharded_old"

    if not os.path.exists(path) and os.path.exists(old) and os.path.exists(tmp):
        raise RuntimeError(f"{path}: interrupted mid-swap; inspect {old} and {tmp} manually")

    src = zarr.open_array(path, mode="r")
    if src.shards is not None:
        return f"{path}: already sharded {src.shards}, skipped"
    if src.ndim != 2:
        raise ValueError(f"{path}: expected a 2D array, got shape {src.shape}")

    shards = _shard_shape(src.chunks, shard_size)
    dst = zarr.create_array(
        tmp, shape=src.shape, dtype=src.dtype, chunks=src.chunks, shards=shards,
        compressors=src.compressors, serializer=src.serializer, filters=src.filters,
        fill_value=src.fill_value, attributes=dict(src.attrs),
        dimension_names=src.metadata.dimension_names, overwrite=True,
    )

    h, w = src.shape
    total_nonzero = 0
    for y0 in range(0, h, shards[0]):
        for x0 in range(0, w, shards[1]):
            ys, xs = slice(y0, min(y0 + shards[0], h)), slice(x0, min(x0 + shards[1], w))
            block = src[ys, xs]
            dst[ys, xs] = block
            if not np.array_equal(dst[ys, xs], block):
                raise RuntimeError(f"{path}: verification failed at block y={y0} x={x0}; {tmp} left in place")
            total_nonzero += int(np.count_nonzero(block))

    # Carry over non-zarr bookkeeping files (e.g. .snakemake_timestamp).
    for entry in os.listdir(path):
        if entry not in ZARR_META:
            shutil.copy2(os.path.join(path, entry), os.path.join(tmp, entry))
    st = os.stat(path)

    n_files_before = sum(len(f) for _, _, f in os.walk(path))
    os.rename(path, old)
    os.rename(tmp, path)
    os.utime(path, (st.st_atime, st.st_mtime))
    n_files_after = sum(len(f) for _, _, f in os.walk(path))

    if not keep_old:
        shutil.rmtree(old)
    return (f"{path}: {n_files_before} -> {n_files_after} files, shards {shards}, "
            f"{total_nonzero} nonzero px verified")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("stores", nargs="+", help="data.zarr store paths")
    p.add_argument("--arrays", nargs="+", default=["psr", "mask", "collagen"])
    p.add_argument("--shard-size", type=int, default=8192)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--keep-old", action="store_true", help="keep <name>.unsharded_old after the swap")
    args = p.parse_args()

    tasks = [os.path.join(s, a) for s in args.stores for a in args.arrays
             if os.path.exists(os.path.join(s, a, "zarr.json"))]
    print(f"{len(tasks)} arrays to process", flush=True)
    failed = 0
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(reshard_array, t, args.shard_size, args.keep_old): t for t in tasks}
        for f in as_completed(futures):
            try:
                print(f"[{time.time() - t0:7.0f}s] OK   {f.result()}", flush=True)
            except Exception as e:
                failed += 1
                print(f"[{time.time() - t0:7.0f}s] FAIL {futures[f]}: {e}", flush=True)
    print(f"done: {len(tasks) - failed} ok, {failed} failed", flush=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
