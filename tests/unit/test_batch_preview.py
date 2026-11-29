"""批量主图渲染的调度回归：参数透传、失败隔离、串行/并行一致性。"""
from pathlib import Path

from modules import dwg_splitter
from modules.dwg_splitter import _render_dwg_previews


class FakeRunner:
    def __init__(self, fail_name=None):
        self.calls = []
        self.fail_name = fail_name

    def render_dwg_preview(self, dwg, png, **kwargs):
        self.calls.append((Path(dwg).name, Path(png).name, dict(kwargs)))
        if self.fail_name and Path(dwg).name == self.fail_name:
            raise RuntimeError("simulated render failure")
        return {"preview_size": [2000, 1414], "frame_norm_bbox": [0.1, 0.1, 0.9, 0.9]}


def _jobs(tmp_path, count=4):
    jobs = []
    for i in range(count):
        dwg = tmp_path / f"u_{i}.dwg"
        png = tmp_path / f"u_{i}.png"
        dwg.write_bytes(b"stub")
        jobs.append(
            {
                "out_dwg": dwg,
                "thumb_png": png,
                "layout_name": "Model",
                "clip_bbox": (0.0, 0.0, 100.0 + i, 50.0),
                "title_roi": [10, 10, 30, 20],
            }
        )
    return jobs


def test_parallel_renders_all_jobs_with_exact_args(tmp_path):
    runner = FakeRunner()
    jobs = _jobs(tmp_path)
    result = _render_dwg_previews(runner, jobs, workers=4)
    assert len(result) == 4
    assert all(v and v["preview_size"] == [2000, 1414] for v in result.values())
    assert sorted(c[0] for c in runner.calls) == sorted(j["out_dwg"].name for j in jobs)
    for call in runner.calls:
        assert call[2]["layout_name"] == "Model"
        assert call[2]["title_roi"] == [10, 10, 30, 20]
        assert call[2]["clip_bbox"][0] == 0.0


def test_single_render_failure_does_not_break_others(tmp_path):
    runner = FakeRunner(fail_name="u_2.dwg")
    jobs = _jobs(tmp_path)
    result = _render_dwg_previews(runner, jobs, workers=4)
    assert len(result) == 4
    assert result[str(jobs[2]["thumb_png"])] is None
    assert result[str(jobs[0]["thumb_png"])] is not None
    assert result[str(jobs[3]["thumb_png"])] is not None


def test_serial_matches_parallel_result_keys(tmp_path):
    jobs = _jobs(tmp_path)
    serial = _render_dwg_previews(FakeRunner(), jobs, workers=1)
    parallel = _render_dwg_previews(FakeRunner(), jobs, workers=4)
    assert sorted(serial) == sorted(parallel)
    assert all(serial[k] == parallel[k] for k in serial)


def test_batch_switch_and_worker_bounds():
    assert hasattr(dwg_splitter, "BATCH_PREVIEW_ENABLED")
    assert hasattr(dwg_splitter, "PREVIEW_WORKERS")
    assert 1 <= dwg_splitter.PREVIEW_WORKERS <= 8
