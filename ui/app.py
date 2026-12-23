"""TraceLink Phase 4 UI (Streamlit): incident timeline + ranked root causes.

Run from the repo root:

    streamlit run ui/app.py --server.port 18501 --server.address 0.0.0.0

The engine URL defaults to ``$TL_ENGINE_URL`` or http://localhost:18600.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from ui import client, view  # noqa: E402

DEFAULT_ENGINE_URL = os.environ.get("TL_ENGINE_URL", client.DEFAULT_ENGINE_URL)

st.set_page_config(page_title="TraceLink — incident root causes", layout="wide")


def render_report(report: dict) -> None:
    """Render one incident report: summary cards, root causes, timeline."""
    s = view.summary(report)
    if not s["detected"]:
        st.warning(f"No incident detected — {s.get('note') or 'no anomalies in window'}")
        return

    st.subheader("Incident")
    c1, c2, c3, c4 = st.columns(4)
    top_score = s["top_score"]
    c1.metric(
        "Likely root cause",
        s["top_service"] or "—",
        f"score {top_score:.2f}" if top_score is not None else None,
    )
    c2.metric("Confidence", f"{s['confidence'] * 100:.1f}%")
    c3.metric(
        "Anchor anomaly",
        f"{s['anchor_service']} · {s['anchor_metric']}",
        s["anchor_value"],
        delta_color="off",
    )
    c4.metric(
        "Timeline events",
        str(s["event_count"]),
        f"{s['anomaly_count']} anomalies in window",
        delta_color="off",
    )
    window = s["window"]
    window_txt = f"{window[0]} → {window[1]}" if len(window) == 2 else "—"
    z_txt = f"z={s['anchor_z']:.1f}" if isinstance(s["anchor_z"], (int, float)) else "z=—"
    st.caption(
        f"Incident window (UTC): {window_txt} · anchor at {s['anchor_ts']} ({z_txt}) · "
        f"services: {', '.join(s['services']) or '—'}"
    )

    st.markdown("### Ranked root causes")
    rows = view.root_cause_rows(report)
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True)
        for rc in report.get("root_causes") or []:
            with st.expander(f"#{rc['rank']} {rc['service']} — score {rc['score']:.4f}"):
                for line in rc.get("evidence") or []:
                    st.markdown(f"- {line}")
    else:
        st.info("No root-cause candidates.")

    st.markdown("### Timeline")
    items = view.timeline_items(report)
    if not items:
        st.info("No timeline events in the incident window.")
        return
    services = sorted({it["service"] for it in items})
    labels = sorted({it["label"] for it in items if it.get("label")})

    f1, f2, f3, f4 = st.columns([2, 2, 2, 3])
    kinds = f1.multiselect("Kind", list(view.KINDS), default=list(view.KINDS), key="f_kind")
    picked_services = f2.multiselect("Service", services, default=services, key="f_service")
    picked_labels = f3.multiselect("Linked by", labels, default=labels, key="f_label")
    trace_id = f4.text_input("Trace ID contains", key="f_trace_id")

    text = st.text_input("Text contains", key="f_text")
    filtered = view.filter_timeline(
        items,
        kinds=kinds,
        services=picked_services,
        labels=picked_labels,
        trace_id=trace_id,
        text=text,
    )
    st.caption(f"{len(filtered)} of {len(items)} events")
    if not filtered:
        st.info("No events match the current filters.")
        return

    buckets = pd.DataFrame(view.timeline_buckets(filtered, bucket_s=15)).set_index("bucket")
    st.bar_chart(buckets[["metric", "log", "trace"]], height=180)
    st.dataframe(pd.DataFrame(view.timeline_rows(filtered)), hide_index=True)


with st.sidebar:
    st.header("TraceLink")
    st.caption("Deterministic incident reconstruction from metrics + logs + traces.")
    engine_url = st.text_input("Engine URL", value=DEFAULT_ENGINE_URL, key="engine_url")
    window_s = st.number_input(
        "Analysis window (s)",
        min_value=60,
        max_value=3600,
        value=900,
        step=60,
        key="analysis_window_s",
    )
    st.caption("The window ends now; the engine anchors the incident on its earliest anomaly.")
    run = st.button("Run analysis", type="primary", key="run_analysis")

if run:
    try:
        with st.spinner("Correlating metrics, logs and traces…"):
            st.session_state["report"] = client.fetch_incident(
                engine_url, analysis_window_s=int(window_s)
            )
        st.session_state["error"] = None
    except Exception as exc:  # surface connection / HTTP errors in the UI
        st.session_state["error"] = f"{type(exc).__name__}: {exc}"

st.title("TraceLink — incident console")

if st.session_state.get("error"):
    st.error(f"Engine request failed: {st.session_state['error']}")

report = st.session_state.get("report")
if report is None:
    st.info("Click **Run analysis** in the sidebar to correlate the latest window.")
else:
    render_report(report)
