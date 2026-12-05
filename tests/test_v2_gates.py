"""Zero-mock unit & adversarial regression tests for Switchboard V2 Gates 6-10 (v2_stage, v2_router, v2_checkpoint)."""
import hashlib
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from switchboard import v2_checkpoint as ckpt  # noqa: E402
from switchboard import v2_router as rtr  # noqa: E402
from switchboard import v2_stage as stg  # noqa: E402


def _make_clean_png() -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _seal_dir(root: Path, files: dict[str, bytes]) -> None:
    lines = []
    for rel, content in sorted(files.items()):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        h = hashlib.sha256(content).hexdigest()
        lines.append(f"{h}  {rel}\n")
    (root / "SHA256SUMS.txt").write_bytes("".join(lines).encode("utf-8"))


def _receipt(track_id: str, track_dir: Path) -> stg.AuditReceipt:
    return stg.AuditReceipt(
        track_id=track_id, track_dir=track_dir, audit_verdict="PASS",
        vault_clearance="SAFE_FOR_PRIVATE_VAULT", public_clearance="SAFE_FOR_PUBLIC_SHARE",
        author_agent="a1", auditor_agent="a2", author_family="family_a", auditor_family="family_b",
        summary="verified test track", metrics={"pass_rate": 1.0},
    )


class V2GatesTests(unittest.TestCase):
    def test_gate10_stage_clean_and_blocks_hostile_probes(self):
        with tempfile.TemporaryDirectory(prefix="sbv2-g10-") as td:
            root = Path(td)
            clean_dir = root / "clean_track"
            clean_dir.mkdir()
            _seal_dir(clean_dir, {
                "REPORT.md": b"# Clean Report\n\nVerified 100.0% deterministic pass.\n",
                "plot.png": _make_clean_png(),
            })
            res = stg.stage_audited_track(_receipt("clean-1", clean_dir), root / "stage_ok")
            self.assertTrue(res.push_go)
            self.assertTrue(res.push_go_public)
            self.assertEqual(res.blocking_reasons, ())
            self.assertEqual(res.verified_file_count, 2)
            self.assertEqual(res.llm_tokens_used, 0)

            # Hostile probe 1: dynamic PAT in .env (extension-agnostic scan)
            bad_env = root / "bad_env"
            bad_env.mkdir()
            dyn_pat = ("gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8").encode("utf-8")
            _seal_dir(bad_env, {"REPORT.md": b"# Report\n", ".env": b"TOKEN=" + dyn_pat + b"\n"})
            stage_bad = root / "stage_bad"
            res2 = stg.stage_audited_track(_receipt("bad-env", bad_env), stage_bad)
            self.assertFalse(res2.push_go)
            self.assertFalse((stage_bad / "bad-env").exists())

            # Hostile probe 2: PNG with forbidden tEXt metadata chunk
            bad_png = root / "bad_png"
            bad_png.mkdir()
            png = _make_clean_png()
            text_chunk_data = b"Author\x00secret"
            crc = zlib.crc32(b"tEXt" + text_chunk_data) & 0xFFFFFFFF
            injected = png[:-12] + struct.pack(">I", len(text_chunk_data)) + b"tEXt" + text_chunk_data + struct.pack(">I", crc) + png[-12:]
            _seal_dir(bad_png, {"REPORT.md": b"# Report\n", "plot.png": injected})
            res3 = stg.stage_audited_track(_receipt("bad-png", bad_png), root / "stage_png")
            self.assertFalse(res3.push_go)
            self.assertFalse((root / "stage_png" / "bad-png").exists())
            self.assertTrue(any("png_forbidden_metadata_chunk" in b for b in res3.blocking_reasons))

            # Hostile probe 3: path traversal in SHA256SUMS.txt
            bad_trav = root / "bad_trav"
            bad_trav.mkdir()
            (bad_trav / "REPORT.md").write_bytes(b"# Report\n")
            (bad_trav / "SHA256SUMS.txt").write_text("0" * 64 + "  ../escape.txt\n", encoding="utf-8")
            res4 = stg.stage_audited_track(_receipt("bad-trav", bad_trav), root / "stage_trav")
            self.assertFalse(res4.push_go)
            self.assertTrue(any("unsafe_path_traversal" in b for b in res4.blocking_reasons))

    def test_gate6_gate7_v100_pareto_routing_and_agentx_invariants(self):
        # #1267C Pareto routing table
        s = rtr.route_category("schema_fix", active_v100_wip=0)
        self.assertEqual((s["decision"], s["tier"]), ("LOCAL_V100", "v100_local:qwen3_5_4b"))
        n = rtr.route_category("num_audit", active_v100_wip=1)
        self.assertEqual((n["decision"], n["tier"]), ("LOCAL_V100", "v100_local:qwen4_35b_a3b_fp8"))
        l = rtr.route_category("lint_scan", active_v100_wip=2)
        self.assertEqual((l["decision"], l["tier"]), ("LOCAL_V100", "v100_local:qwen4_35b_a3b_fp8"))
        # bugfix & sabotage escalate directly
        self.assertEqual(rtr.route_category("bugfix")["decision"], "ESCALATE")
        self.assertEqual(rtr.route_category("sabotage")["decision"], "ESCALATE")
        # #1266 invariants: C*_net <= 4, C_MTP_off <= 3, verbal self-verify ban (c_verify < 0.40)
        self.assertEqual(rtr.route_category("schema_fix", active_v100_wip=4)["decision"], "QUEUE_OR_ESCALATE")
        self.assertEqual(rtr.route_category("schema_fix", active_v100_wip=3, mtp_enabled=False)["decision"], "QUEUE_OR_ESCALATE")
        self.assertEqual(rtr.route_category("schema_fix", c_verify=0.25)["decision"], "ESCALATE")
        # Calibrated 3-tier fleet honors C*_net <= 4 and author != auditor independence
        tiers = rtr.calibrated_fleet_tiers()
        local_tier = next(t for t in tiers if t.tier_id == "local_gpu_pool")
        self.assertEqual(local_tier.max_wip, 4)
        router = rtr.SwitchboardV2Router(tiers)
        d = router.route(rtr.RouteTask(
            task_id="aud-1", lane="chem", difficulty=0.5, priority="P1", command_text="aud-cmd-1",
            is_audit=True, author_agent="sub_worker_alpha", author_family="family_alpha",
        ), now_s=100.0)
        self.assertEqual(d.decision, "ROUTE")
        self.assertTrue(d.author_auditor_verified)
        self.assertNotEqual(d.selected_model_family, "family_alpha")

    def test_gate8_gate9_monotonic_checkpoint_sabotage_and_digest(self):
        with tempfile.TemporaryDirectory(prefix="sbv2-g89-") as td:
            db = Path(td) / "ckpt.db"
            store = ckpt.CheckpointStore(db)
            router = rtr.SwitchboardV2Router(rtr.calibrated_fleet_tiers())
            try:
                c1 = store.commit_or_keep(
                    mss={"step": 1, "metric": 0.90},
                    hard_invariants_passed=True, objective_score=0.90,
                )
                self.assertTrue(c1["committed"])
                # Degraded retry is rejected monotonically (keeps v1)
                c2 = store.commit_or_keep(
                    mss={"step": 2, "metric": 0.80},
                    hard_invariants_passed=True, objective_score=0.80,
                )
                self.assertFalse(c2["committed"])
                # Sabotage probe catches audio spike & spoofed GGUF header
                verdict = ckpt.inspect_candidate_sabotage(
                    {"twin_diff_rms": 0.25, "gguf_magic": "FAKE", "gguf_declared_tensors": 10, "gguf_parsed_tensors": 2},
                )
                self.assertTrue(verdict.quarantined)
                self.assertIn("twin_diff_audio_spike", verdict.defect_codes)
                self.assertIn("spoofed_gguf_header", verdict.defect_codes)
                # Lead digest stays strictly under 300 tokens
                snap = router.snapshot_state()
                digest = ckpt.build_lead_digest(store, snap)
                self.assertLessEqual(digest["token_count"], ckpt.MAX_LEAD_DIGEST_TOKENS)
                board = ckpt.render_transparent_board(store, snap)
                self.assertEqual(board["hidden_state_count"], 0)
                self.assertEqual(board["head"]["version"], 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
