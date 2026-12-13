"""Tests for GPU_METRICS_EXPORTER = "OMNISTAT" (AMD GPUs), with fake sacct and Prometheus.

The fake Prometheus answers by metric name and returns series labelled the way
Omnistat labels them (instance "<node>:8000", card); values are made up.
"""
import base64
import gzip
import json
import os
import time
from types import SimpleNamespace
import pytest
import config as c
from jobstats import Jobstats
from output_formatters import ClassicOutput

DEVNULL = open(os.devnull, 'w')
NODE = "gpu-n1"
JOBID = "4242"
CLUSTER = "amdcluster"
GIB = 1024**3
FIELDS = ",".join(["jobidraw", "start", "end", "cluster", "alloctres", "admincomment",
                   "user", "account", "state", "nnodes", "ncpus", "reqmem", "qos",
                   "partition", "timelimitraw", "jobname"])
OMNISTAT_GPU_METRICS = {
    "Util":  {"metric": "duty_cycle", "operation": "avg_over_time", "show_overall": True,
              "show_per_gpu": True, "write_to_db": True},
    "Power": {"metric": "power_usage_milliwatts", "operation": "avg_over_time",
              "show_overall": False, "show_per_gpu": True, "write_to_db": True},
    "Temp":  {"metric": "temperature_celsius", "operation": "max_over_time",
              "show_overall": False, "show_per_gpu": True, "write_to_db": True},
}
# checked in order: the used-memory query also names rocm_vram_total_bytes
PROM_VALUES = [("rocm_vram_used_percentage", str(16 * GIB)),
               ("rocm_vram_total_bytes", str(64 * GIB)),
               ("rocm_utilization_percentage", "37.5"),
               ("rocm_average_socket_power_watts", "350000"),
               ("rocm_temperature_celsius", "61"),
               ("nvidia_gpu_memory_used_bytes", str(10 * GIB)),
               ("nvidia_gpu_memory_total_bytes", str(80 * GIB)),
               ("nvidia_gpu_duty_cycle", "50")]
CGROUP_VALUES = {"memory_total": "1073741824", "rss": "536870912",
                 "cpu_total": "3600", "cgroup_cpus": "4"}


def prom_payload(query):
    for key, value in CGROUP_VALUES.items():
        if "cgroup_" in query and key in query:
            return [{"metric": {"instance": f"{NODE}:9306"}, "value": [0, value]}]
    value = next((v for k, v in PROM_VALUES if k in query), "0")
    label = "minor_number" if "nvidia_" in query else "card"
    return [{"metric": {"instance": f"{NODE}:8000", label: g}, "value": [0, value]}
            for g in ("0", "1")]


def make_job(mocker, gres="gres/gpu=2,", gpu_series=True, admincomment="", end="Unknown"):
    """A 2-GPU job (running by default); returns (stats, PromQL queries sent)."""
    start = int(time.time()) - 3600
    cols = ('JobIDRaw|Start|End|Cluster|AllocTRES|AdminComment|User|Account|'
            'State|NNodes|NCPUS|ReqMem|QOS|Partition|TimelimitRaw|JobName\n')
    state = "RUNNING" if end == "Unknown" else "COMPLETED"
    data = (f'{JOBID}|{start}|{end}|{CLUSTER}|billing=4,cpu=4,{gres}mem=1G,node=1|'
            f'{admincomment}|aturing|physics|{state}|1|4|1G|gpu|gpu|1440|train\n')

    def check_output(cmd, stderr=DEVNULL):
        if cmd == ["sacct", "-V"]:
            return b"slurm 25.11.5\n"
        if cmd == ["sacct", "-P", "-X", "-o", FIELDS, "-j", JOBID]:
            return bytes(cols + data, "utf-8")

    queries = []

    def get(url, params):
        queries.append(params["query"])
        result = prom_payload(params["query"])
        if not gpu_series and "rocm_" in params["query"]:
            result = []  # node without GPUs: Omnistat has no series for it
        payload = {"status": "success", "data": {"result": result}}
        return SimpleNamespace(json=lambda: payload)

    mocker.patch("subprocess.check_output", side_effect=check_output)
    mocker.patch("requests.get", side_effect=get)
    return Jobstats(jobid=JOBID, prom_server="DUMMY-SERVER"), queries


@pytest.fixture
def omnistat_job(mocker, monkeypatch):
    monkeypatch.setattr(c, "GPU_METRICS_EXPORTER", "OMNISTAT")
    monkeypatch.setattr(c, "GPU_METRICS", OMNISTAT_GPU_METRICS)
    return make_job(mocker)


def gpu_queries(queries):
    return [q for q in queries if "cgroup_" not in q]


def test_omnistat_queries_are_joined_to_the_job_per_node(omnistat_job):
    _, queries = omnistat_job
    gpu = gpu_queries(queries)
    assert len(gpu) == 6  # 3 basic + 3 detailed
    job = f"and on(instance) rmsjob_info{{cluster='{CLUSTER}',jobid='{JOBID}'}})[3600s:15s]"
    for q in gpu:
        assert job in q, q
        assert "nvidia" not in q


def test_omnistat_memory_used_is_converted_to_bytes(omnistat_job):
    _, queries = omnistat_job
    q = next(q for q in queries if "rocm_vram_used_percentage" in q)
    assert q.startswith("max_over_time(((rocm_vram_used_percentage")
    assert f"/ 100 * on(instance, card) group_left rocm_vram_total_bytes{{cluster='{CLUSTER}'}}" in q


def test_omnistat_overall_utilization_is_average(omnistat_job):
    _, queries = omnistat_job
    assert gpu_queries(queries)[2].startswith("avg_over_time(((rocm_utilization_percentage")


def test_omnistat_series_parsed_per_card(omnistat_job):
    stats, _ = omnistat_job
    node = stats.sp_node[NODE]
    assert node["gpu_total_memory"] == {"0": 64 * GIB, "1": 64 * GIB}
    assert node["gpu_used_memory"] == {"0": 16 * GIB, "1": 16 * GIB}
    assert stats.gpu_util__node_util_index == [(NODE, 37.5, "0"), (NODE, 37.5, "1")]
    assert stats.gpu_util_error_code == 0
    assert stats.gpu_mem_error_code == 0


def test_omnistat_detailed_metrics_use_nvidia_units(omnistat_job):
    stats, _ = omnistat_job
    by_name = {gm.name: gm for gm in stats.detailed_gpu_metrics}
    assert by_name["Power"].node_value_index == [(NODE, 350.0, "0"), (NODE, 350.0, "1")]  # W
    assert by_name["Temp"].node_value_index == [(NODE, 61, "0"), (NODE, 61, "1")]
    assert by_name["Util"].is_percentage
    assert all(gm.error_code == 0 for gm in stats.detailed_gpu_metrics)


def test_omnistat_report_shows_gpu_memory(omnistat_job):
    stats, _ = omnistat_job
    report = ClassicOutput(stats).output(no_color=True)
    assert f"{NODE} (GPU 0): 16.0GB/64GB (25.0%)" in report
    assert f"{NODE} (GPU 1): 37.5%" in report


def test_omnistat_dram_is_a_fraction_like_nvml(omnistat_job):
    stats, _ = omnistat_job
    q = stats.gpu_metric_query_string("dram_bw_util_percent", "avg_over_time")
    assert q.startswith("avg_over_time(((rocm_vram_busy_percentage{{cluster='{cluster}'}} / 100)")


def test_omnistat_unknown_metric_is_rejected(omnistat_job):
    stats, _ = omnistat_job
    with pytest.raises(SystemExit):
        stats.gpu_metric_query_string("sm_util_percent", "avg_over_time")


def test_nvml_queries_unchanged(mocker, monkeypatch):
    monkeypatch.setattr(c, "GPU_METRICS_EXPORTER", "NVML")
    monkeypatch.setattr(c, "GPU_EXPORTER_JOBID", True)
    monkeypatch.setattr(c, "GPU_METRICS", {})
    stats, queries = make_job(mocker)
    sel = f"{{cluster='{CLUSTER}',jobid='{JOBID}'}}[3600s:])"
    assert gpu_queries(queries) == [
        "max_over_time(nvidia_gpu_memory_total_bytes" + sel,
        "max_over_time(nvidia_gpu_memory_used_bytes" + sel,
        f"avg_over_time((nvidia_gpu_duty_cycle{{cluster='{CLUSTER}',jobid='{JOBID}'}} or "
        f"(nvidia_gpu_graphics_util_percent{{cluster='{CLUSTER}',jobid='{JOBID}'}} * 100))[3600s:])"]
    assert stats.sp_node[NODE]["gpu_used_memory"] == {"0": 10 * GIB, "1": 10 * GIB}


def test_omnistat_works_with_the_shipped_gpu_metrics(mocker, monkeypatch):
    monkeypatch.setattr(c, "GPU_METRICS_EXPORTER", "OMNISTAT")
    stats, queries = make_job(mocker)  # c.GPU_METRICS left as config.py ships it
    assert len(gpu_queries(queries)) == 6  # 3 basic + DRAM BW, Power, Temp
    report = ClassicOutput(stats).output(no_color=True)
    assert "GPU Power Usage per node" in report
    assert "Streaming Multiprocessor" not in report


# ---- clusters without GPU GRES (whole nodes allocated, as Omnistat assumes)

def test_omnistat_shared_node_records_no_gpu_data(mocker, monkeypatch, capsys):
    monkeypatch.setattr(c, "GPU_METRICS_EXPORTER", "OMNISTAT")
    monkeypatch.setattr(c, "GPU_METRICS", OMNISTAT_GPU_METRICS)
    stats, queries = make_job(mocker, gres="gres/gpu=1,")  # the node has 2
    assert not any(k.startswith("gpu_") for k in stats.sp_node[NODE])
    assert len(gpu_queries(queries)) == 3  # no detailed queries
    assert stats.gpu_util_error_code == 1
    assert "allocated 1" in capsys.readouterr().err
    ClassicOutput(stats).output(no_color=True)


def test_omnistat_without_gres_counts_gpus_from_omnistat(mocker, monkeypatch):
    monkeypatch.setattr(c, "GPU_METRICS_EXPORTER", "OMNISTAT")
    monkeypatch.setattr(c, "GPU_METRICS", OMNISTAT_GPU_METRICS)
    stats, queries = make_job(mocker, gres="")
    assert stats.gpus == 2
    assert len(gpu_queries(queries)) == 6
    assert stats.gpu_mem__node_used_total_index == [(NODE, 16 * GIB, 64 * GIB, "0"),
                                                    (NODE, 16 * GIB, 64 * GIB, "1")]


def test_omnistat_cpu_only_node_stays_cpu_only(mocker, monkeypatch):
    monkeypatch.setattr(c, "GPU_METRICS_EXPORTER", "OMNISTAT")
    monkeypatch.setattr(c, "GPU_METRICS", OMNISTAT_GPU_METRICS)
    stats, queries = make_job(mocker, gres="", gpu_series=False)
    assert stats.gpus == 0
    assert len(gpu_queries(queries)) == 3  # basic GPU queries only, no detailed ones
    assert "gpu_utilization" not in stats.sp_node[NODE]


def test_omnistat_stored_job_without_gres_shows_gpus(mocker, monkeypatch):
    monkeypatch.setattr(c, "GPU_METRICS_EXPORTER", "OMNISTAT")
    monkeypatch.setattr(c, "GPU_METRICS", {})
    nodes = {NODE: {"cpus": 4, "total_memory": 1073741824, "used_memory": 536870912,
                    "total_time": 3600, "gpu_utilization": {"0": 80, "1": 20},
                    "gpu_total_memory": {"0": 64 * GIB, "1": 64 * GIB},
                    "gpu_used_memory": {"0": 32 * GIB, "1": 8 * GIB}}}
    blob = json.dumps({"gpus": 2, "nodes": nodes, "total_time": 3600})
    js1 = "JS1:" + base64.b64encode(gzip.compress(blob.encode("ascii"))).decode("ascii")
    stats, queries = make_job(mocker, gres="", admincomment=js1, end=str(int(time.time())))
    assert queries == []  # read from the stored summary, not Prometheus
    assert stats.gpus == 2
    report = ClassicOutput(stats).output(no_color=True)
    assert f"{NODE} (GPU 0): 32.0GB/64GB (50.0%)" in report
