"""The tracked vault graph build never reaches the public tree (2026-12-10).

graph.json and vault-graph.html are a 2026-08-18 build over the real vault: they carry real note paths. The public
scrub drops both by path; the builder code beside them stays public.
"""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("scrub_public_tree", ROOT / "scripts" / "scrub-public-tree.py")
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

BUILD = ("src/second_brain/knowledge_graph/graph.json", "src/second_brain/knowledge_graph/vault-graph.html")


def test_build_output_is_dropped_by_path():
    for p in BUILD:
        assert p in s.DROP_PATHS


def test_builder_code_stays_public():
    for p in ("src/second_brain/knowledge_graph/build_graph.py", "src/second_brain/knowledge_graph/lexicon.py"):
        assert p not in s.DROP_PATHS
        assert Path(p).name not in s.DROP_FILES


def test_retired_and_quadlet_unit_names_are_not_emails():
    # 2026-12-10: push-public refused the demo retirement on 'corporatetraveldc-client-demo@.container.retired'
    for name in (b"corporatetraveldc-client-demo@.container.retired", b"example-unit@.timer.retired",
                 b"example-unit@.container"):
        assert name.endswith(s.ALLOWED_EMAIL_DOMAIN_SUFFIXES)
