"""
Tests for sharded Zarr v3 output writing:
  - decon_seg_zarr._ShardedWriter (buffers chunk results per shard, writes each
    shard once) must store exactly what plain per-chunk writes would.
  - reshard_zarr.reshard_array (in-place conversion of old unsharded outputs)
    must be lossless, keep bookkeeping files/mtime, and be idempotent.
"""
import os
import random
import sys

import numpy as np
import pytest
import zarr

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))

from decon_seg_zarr import _ShardedWriter, _shard_key, _shard_shape  # noqa: E402
from reshard_zarr import reshard_array  # noqa: E402

CHUNK = (16, 16)
SHARD = (64, 64)
# Deliberately not a multiple of the shard (or chunk) size -> partial edge shards/chunks.
SHAPE = (150, 170)


def _regions(shape, chunk):
    h, w = shape
    return [(slice(0, 3), slice(0, 1), slice(y, min(y + chunk[0], h)), slice(x, min(x + chunk[1], w)))
            for y in range(0, h, chunk[0]) for x in range(0, w, chunk[1])]


def _fake_result(region, rng):
    """Deterministic per-region data; ~1/3 of regions are tissue-free (None)."""
    if rng.random() < 0.33:
        return None
    hh = region[-2].stop - region[-2].start
    ww = region[-1].stop - region[-1].start
    return {
        "psr": rng_array(rng, (hh, ww), np.uint16, 1, 65535),
        "mask": np.ones((hh, ww), np.uint8),
        "collagen": rng_array(rng, (hh, ww), np.uint8, 0, 2),
    }


def rng_array(rng, shape, dtype, lo, hi):
    return np.random.default_rng(rng.randrange(1 << 30)).integers(lo, hi, size=shape, dtype=dtype)


def _make_arrays(root, shards):
    return {name: zarr.create_array(str(root / name), shape=SHAPE, dtype=dt, chunks=CHUNK,
                                    shards=shards, overwrite=True)
            for name, dt in [("psr", np.uint16), ("mask", np.uint8), ("collagen", np.uint8)]}


def _key(region):
    return (region[-2].start, region[-1].start)


def _n_files(path):
    return sum(len(f) for _, _, f in os.walk(path))


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_sharded_writer_matches_plain_chunk_writes(tmp_path, seed):
    rng = random.Random(seed)
    regions = _regions(SHAPE, CHUNK)
    results = {_key(reg): _fake_result(reg, rng) for reg in regions}

    # Reference: old behaviour, unsharded, one write per non-empty chunk.
    ref = _make_arrays(tmp_path / "ref", shards=None)
    for reg in regions:
        res = results[_key(reg)]
        if res is not None:
            for name, data in res.items():
                ref[name][reg[-2], reg[-1]] = data

    # New behaviour, completing in a shuffled order (as parallel workers would).
    out = _make_arrays(tmp_path / "out", shards=SHARD)
    writer = _ShardedWriter(out, SHARD, regions)
    shuffled = regions[:]
    rng.shuffle(shuffled)
    for reg in shuffled:
        writer.add(reg, results[_key(reg)])
    writer.close()

    assert writer.buffers == {}
    for name in out:
        assert out[name].shards == SHARD
        np.testing.assert_array_equal(out[name][:], ref[name][:])
    # One file per (non-empty) shard: at most ceil(150/64)*ceil(170/64) = 9.
    assert _n_files(tmp_path / "out" / "psr" / "c") <= 9


def test_shard_with_no_tissue_is_never_written(tmp_path):
    regions = _regions(SHAPE, CHUNK)
    out = _make_arrays(tmp_path, shards=SHARD)
    writer = _ShardedWriter(out, SHARD, regions)
    for reg in regions:
        writer.add(reg, None)
    writer.close()
    assert not os.path.exists(tmp_path / "psr" / "c")
    assert not out["psr"][:].any()


def test_close_raises_if_a_shard_never_completes(tmp_path):
    regions = _regions(SHAPE, CHUNK)
    out = _make_arrays(tmp_path, shards=SHARD)
    writer = _ShardedWriter(out, SHARD, regions)
    for reg in regions[:-1]:  # the last region's result never arrives
        shape = (reg[-2].stop - reg[-2].start, reg[-1].stop - reg[-1].start)
        writer.add(reg, {k: np.ones(shape, out[k].dtype) for k in out})
    with pytest.raises(RuntimeError, match="never completed"):
        writer.close()


def test_shard_shape_rounds_up_to_chunk_multiple():
    assert _shard_shape((1024, 1024), 8192) == (8192, 8192)
    assert _shard_shape((1024, 1024), 5000) == (5120, 5120)
    assert _shard_shape((1024, 512), 1000) == (1024, 1024)


def test_shard_key():
    reg = (slice(0, 3), slice(0, 1), slice(130, 146), slice(64, 80))
    assert _shard_key(reg, SHARD) == (2, 1)


def test_reshard_array_is_lossless_and_idempotent(tmp_path):
    path = tmp_path / "data.zarr" / "collagen"
    src = zarr.create_array(str(path), shape=SHAPE, dtype=np.uint8, chunks=CHUNK,
                            compressors=zarr.codecs.ZstdCodec(level=0), attributes={"note": "x"})
    data = np.zeros(SHAPE, np.uint8)
    data[20:90, 30:160] = np.random.default_rng(0).integers(0, 2, size=(70, 130), dtype=np.uint8)
    src[:] = data
    (path / ".snakemake_timestamp").touch()
    os.utime(path, (1_600_000_000, 1_600_000_000))
    n_before = _n_files(path)

    msg = reshard_array(str(path), shard_size=64)
    assert "->" in msg

    dst = zarr.open_array(str(path), mode="r")
    assert dst.shards == (64, 64) and dst.chunks == CHUNK
    assert dict(dst.attrs) == {"note": "x"}
    np.testing.assert_array_equal(dst[:], data)
    assert (path / ".snakemake_timestamp").exists()
    assert os.stat(path).st_mtime == 1_600_000_000
    assert _n_files(path) < n_before
    assert not os.path.exists(str(path) + ".unsharded_old")
    assert not os.path.exists(str(path) + ".reshard_tmp")

    assert "already sharded" in reshard_array(str(path), shard_size=64)
