from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from benchmarks.run import Cluster


def test_benchmark_credentials_are_ephemeral_and_piped(tmp_path: Path) -> None:
    # Stub PostgreSQL itself: the test checks the actual subprocess contract and file paths.
    for name in ("first", "second"):
        (tmp_path / name / "data").mkdir(parents=True)
    with patch("benchmarks.run.subprocess.run") as run:
        first = Cluster(tmp_path, tmp_path / "first")
        second = Cluster(tmp_path, tmp_path / "second")

    assert run.call_count == 2
    calls = zip(run.call_args_list, (first, second), ("first", "second"), strict=True)
    for call, cluster, name in calls:
        credential = urlsplit(cluster.url("postgres")).password
        assert credential is not None
        assert len(credential) == 64
        assert call.kwargs["input"] == credential + "\n"
        assert call.kwargs["text"] is True
        assert "/dev/stdin" in call.args[0]
        assert credential not in " ".join(map(str, call.args[0]))
        assert not (tmp_path / name / "password").exists()
        assert urlsplit(cluster.url("navis_migrator")).password == credential

    assert urlsplit(first.url("postgres")).password != urlsplit(second.url("postgres")).password
