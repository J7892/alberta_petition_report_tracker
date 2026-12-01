import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from checkers import bc_foi, ontario_cbl, table_cell, text
from monitor_utils import MonitorError, get_html_diff, write_github_output_multiline
import run_monitors


class FakeResponse:
    def __init__(self, text_body, status_code=200):
        self.text = text_body
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestTableCellHandler(unittest.TestCase):
    def test_last_row_does_not_swallow_trailing_html(self):
        html = """
        <html><body>
          <table>
            <tr><td>Layout</td><td>
              <table>
                <tr>
                  <td>1</td>
                  <td>2026 A Referendum\nRelating to&nbsp;Alberta Independence</td>
                  <td>Proponent</td>
                  <td>2026-01-01</td>
                  <td>Due:&nbsp;September 3, 2026</td>
                </tr>
              </table>
            </td></tr>
          </table>
          <script>var afterTable = "must not leak";</script>
          <footer>Footer text</footer>
        </body></html>
        """
        status = table_cell.parse_table_cell(
            html,
            row_match="2026 A Referendum Relating to Alberta Independence",
            cell_index=4,
        )
        self.assertEqual(status, "Due: September 3, 2026")

    def test_unclosed_coldfusion_tr_and_td_tags(self):
        html = """
        <html><body><table>
          <tr>
            <td class="ListCellW1">2026
            <td class="ListCellW1">2026 A Referendum Relating to Alberta Independence
            <td class="ListCellW1">MITCH SYLVESTRE<br>CFO
            <td class="ListCellW1">January 3, 2026
            <td class="ListCellW1">
              Due: September 3, 2026
          <tr>
            <td class="ListCellW2">2026
            <td class="ListCellW2">Next Row
        </table></body></html>
        """
        status = table_cell.parse_table_cell(
            html,
            row_match="2026 A Referendum Relating to Alberta Independence",
            cell_index=4,
        )
        self.assertEqual(status, "Due: September 3, 2026")

    def test_missing_row_raises_monitor_error(self):
        html = "<table><tr><td>Other</td><td>B</td><td>C</td><td>D</td><td>E</td></tr></table>"
        with self.assertRaises(MonitorError) as ctx:
            table_cell.parse_table_cell(html, row_match="Target", cell_index=4)
        self.assertEqual(ctx.exception.exit_code, 3)

    def test_empty_target_cell_raises_monitor_error(self):
        html = """
        <table><tr>
          <td>1</td>
          <td>2026 A Referendum Relating to Alberta Independence</td>
          <td>P</td><td>D</td><td>   </td>
        </tr></table>
        """
        with self.assertRaises(MonitorError) as ctx:
            table_cell.parse_table_cell(
                html,
                row_match="2026 A Referendum Relating to Alberta Independence",
                cell_index=4,
            )
        self.assertEqual(ctx.exception.exit_code, 3)


class TestBcFoiHandler(unittest.TestCase):
    def _make_next_data_html(self, items):
        result_children = [
            {
                "name": "result",
                "fields": [{"name": k, "value": v} for k, v in item.items()],
            }
            for item in items
        ]
        payload = {
            "props": {
                "pageProps": {
                    "data": {
                        "results": [
                            {
                                "components": [
                                    {
                                        "type": "SEARCH_INSTANCE",
                                        "children": [
                                            {
                                                "name": "search_body",
                                                "children": [
                                                    {
                                                        "name": "search_results",
                                                        "children": result_children,
                                                    }
                                                ],
                                            }
                                        ],
                                    }
                                ]
                            }
                        ]
                    }
                }
            }
        }
        encoded = json.dumps(payload).replace("<", "\\u003c")
        return f'<html><body><script id="__NEXT_DATA__" type="application/json">{encoded}</script></body></html>'

    def _sample_config(self, state_file="status_bc_foi.json"):
        return {
            "id": "bc_foi",
            "name": "B.C. FOI Completed Requests",
            "type": "bc_foi",
            "url": "https://www2.gov.bc.ca/gov/search?test",
            "url_template": "https://example.com/search?page={page}&x=1",
            "max_pages": 10,
            "max_stored_uids": 1000,
            "state_file": state_file,
        }

    def test_prune_uid_map_retains_dateless_and_backdated_current_uids(self):
        old_uids = {f"OLD-{i:04d}": f"2026-05-{(i % 28) + 1:02d}" for i in range(1050)}
        current_uids = {"NEW-DATELESS": "", "NEW-BACKDATED": "2020-01-01"}
        merged = {**old_uids, **current_uids}
        pruned = bc_foi.prune_uid_map(merged, current_uids, max_total=1000)
        self.assertEqual(len(pruned), 1000)
        self.assertIn("NEW-DATELESS", pruned)
        self.assertIn("NEW-BACKDATED", pruned)

    def test_corrupted_state_raises_monitor_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "status_bc_foi.json"
            state_path.write_text("{bad json", encoding="utf-8")
            with self.assertRaises(MonitorError) as ctx:
                bc_foi.run(self._sample_config(str(state_path)))
            self.assertEqual(ctx.exception.exit_code, 3)

    def test_pagination_beyond_two_pages_and_html_escaping(self):
        p1_items = [
            {
                "recordUid": "FOI-3",
                "title": "<script>alert(1)</script>",
                "url": "https://example.com/?a=1&b=2",
                "description": "Desc & <tag>",
                "Publication Date": "2026-11-30",
            }
        ]
        p2_items = [
            {
                "recordUid": "FOI-2",
                "title": "Second",
                "url": "https://example.com/2",
                "description": "Older",
                "Publication Date": "2026-11-29",
            }
        ]
        p3_items = [
            {
                "recordUid": "FOI-1",
                "title": "Already Known",
                "url": "https://example.com/1",
                "description": "Known",
                "Publication Date": "2026-11-28",
            }
        ]
        pages = {
            1: self._make_next_data_html(p1_items),
            2: self._make_next_data_html(p2_items),
            3: self._make_next_data_html(p3_items),
        }

        def fake_fetch(url, headers=None, timeout=30):
            for p, html_body in pages.items():
                if f"page={p}&" in url:
                    return FakeResponse(html_body)
            raise AssertionError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "status_bc_foi.json"
            state_path.write_text(
                json.dumps({"uids": {"FOI-1": "2026-11-28"}}), encoding="utf-8"
            )
            with patch("checkers.bc_foi.fetch_with_retries", side_effect=fake_fetch):
                outcome = bc_foi.run(self._sample_config(str(state_path)))

            self.assertTrue(outcome.changed)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("FOI-2", saved["uids"])
            self.assertIn("FOI-3", saved["uids"])
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", outcome.email_html)
            self.assertNotIn("<script>alert(1)</script>", outcome.email_html)
            self.assertLess(
                outcome.email_html.index("Second"),
                outcome.email_html.index("&lt;script&gt;"),
            )


class TestTextHandlerAndDiff(unittest.TestCase):
    def test_extract_page_lines_strips_scripts_and_scopes_selector(self):
        html = """
        <html>
          <head><style>.x{color:red;}</style></head>
          <body>
            <header>Skip Header</header>
            <main>
              <script>console.log("ignore me");</script>
              <h1>Our Mission</h1><p>Line two</p>
              <noscript>Enable JS</noscript>
            </main>
          </body>
        </html>
        """
        lines = text.extract_page_lines(html, selector="main")
        self.assertEqual(lines, ["Our Mission", "Line two"])

    def test_html_diff_context_line_strips_single_diff_space(self):
        diff_html = get_html_diff(["a", "b", "c"], ["a", "x", "c"])
        self.assertIn("&nbsp;&nbsp;a</div>", diff_html)
        self.assertNotIn("&nbsp;&nbsp; a</div>", diff_html)
        self.assertIn("white-space: pre-wrap;", diff_html)

    def test_corrupted_text_state_raises_monitor_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "status_text.json"
            state_path.write_text("{bad json", encoding="utf-8")
            cfg = {
                "id": "sample",
                "name": "Sample",
                "type": "text",
                "url": "https://example.com",
                "state_file": str(state_path),
            }
            with patch(
                "checkers.text.fetch_with_retries",
                return_value=FakeResponse("<html><body><p>OK</p></body></html>"),
            ):
                with self.assertRaises(MonitorError) as ctx:
                    text.run(cfg)
                self.assertEqual(ctx.exception.exit_code, 3)


class TestOntarioHandler(unittest.TestCase):
    def test_skips_layout_table_and_handles_pagination_and_duplicate_names(self):
        page1_html = """
        <html><body>
          <nav aria-label="Breadcrumb page navigation">
            <a href="https://ontario.ca/home">Ignore Breadcrumb</a>
            <a href="/en/CBL/home">Ignore Home</a>
          </nav>
          <table><tr><td>Banner</td></tr></table>
          <table>
            <thead><tr><th>Business or individual name</th></tr></thead>
            <tbody>
              <tr><td><a href="/en/CBL/businessdetail/aaaa1111-0000-0000-0000-000000000001">Dup Co</a></td></tr>
            </tbody>
          </table>
          <ul class="pagination">
            <li><a href="/en/CBL/searchresult?page=2">2</a></li>
          </ul>
        </body></html>
        """
        page2_html = """
        <html><body>
          <table>
            <tbody>
              <tr><td><a href="/en/CBL/businessdetail/bbbb2222-0000-0000-0000-000000000002">Dup Co</a></td></tr>
            </tbody>
          </table>
        </body></html>
        """
        detail_1 = '<table class="table"><tr><th>Name</th><td>Dup Co A</td></tr></table>'
        detail_2 = '<table class="table"><tr><th>Name</th><td>Dup Co B</td></tr></table>'

        def fake_fetch(url, headers=None, timeout=20):
            if "page=2" in url:
                return FakeResponse(page2_html)
            if "aaaa1111" in url:
                return FakeResponse(detail_1)
            if "bbbb2222" in url:
                return FakeResponse(detail_2)
            if url == "https://www.consumerbewarelist.mgs.gov.on.ca/en/CBL/searchresult":
                return FakeResponse(page1_html)
            raise AssertionError(f"Unexpected crawl URL: {url}")

        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "status_ontario.json"
            cfg = {
                "id": "ontario_cbl",
                "name": "Ontario Consumer Beware List (Ticket Sales)",
                "type": "ontario_cbl",
                "url": "https://www.consumerbewarelist.mgs.gov.on.ca/en/CBL/searchresult",
                "base_url": "https://www.consumerbewarelist.mgs.gov.on.ca",
                "state_file": str(state_path),
            }
            # Run 1 initializes baseline silently without alerting
            with patch("checkers.ontario_cbl.fetch_with_retries", side_effect=fake_fetch):
                init_outcome = ontario_cbl.run(cfg)

            self.assertFalse(init_outcome.changed)
            self.assertTrue(init_outcome.initial_baseline)
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["companies"]), 2)
            self.assertIn("Dup Co (aaaa1111)", saved["companies"])
            self.assertIn("Dup Co (bbbb2222)", saved["companies"])

            # Run 2 against an earlier 1-company baseline detects the 2nd company as added
            state_path.write_text(
                json.dumps(
                    {
                        "companies": {
                            "Dup Co": saved["companies"]["Dup Co (aaaa1111)"]
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch("checkers.ontario_cbl.fetch_with_retries", side_effect=fake_fetch):
                change_outcome = ontario_cbl.run(cfg)
            self.assertTrue(change_outcome.changed)

    def test_soft_error_detail_page_returns_none(self):
        self.assertIsNone(
            ontario_cbl.parse_company_details("<html><body>Maintenance</body></html>")
        )
        self.assertIsNone(ontario_cbl.parse_company_details('<table class="table"></table>'))

    def test_zero_links_when_baseline_nonempty_raises(self):
        empty_results_html = """
        <html><body>
          <table><thead><tr><th>Business or individual name</th></tr></thead><tbody></tbody></table>
        </body></html>
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "status_ontario.json"
            state_path.write_text(
                json.dumps(
                    {"companies": {"Existing Co": {"url": "x", "details": {"A": "1"}}}}
                ),
                encoding="utf-8",
            )
            cfg = {
                "id": "ontario_cbl",
                "name": "Ontario",
                "type": "ontario_cbl",
                "url": "https://www.consumerbewarelist.mgs.gov.on.ca/en/CBL/searchresult",
                "state_file": str(state_path),
            }
            with patch(
                "checkers.ontario_cbl.fetch_with_retries",
                return_value=FakeResponse(empty_results_html),
            ):
                with self.assertRaises(MonitorError) as ctx:
                    ontario_cbl.run(cfg)
                self.assertEqual(ctx.exception.exit_code, 3)

    def test_compare_companies_detects_removed_field(self):
        old = {
            "Co": {
                "url": "https://www.consumerbewarelist.mgs.gov.on.ca/en/CBL/businessdetail/1234",
                "details": {"Phone": "123", "RemovedField": "old"},
            }
        }
        cur = {
            "Co": {
                "url": "https://www.consumerbewarelist.mgs.gov.on.ca/en/CBL/businessdetail/1234",
                "details": {"Phone": "123"},
            }
        }
        added, removed, modified = ontario_cbl.compare_companies(old, cur)
        self.assertEqual(added, [])
        self.assertEqual(removed, [])
        self.assertEqual(len(modified), 1)
        self.assertEqual(modified[0][2], [("RemovedField", "old", "")])

    def test_multiline_output_uses_uuid_delimiter(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            gh_out = Path(tmpdir) / "gh_out.txt"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                write_github_output_multiline("change_details", "line1\nEOF\nline2")
            content = gh_out.read_text(encoding="utf-8")
            self.assertIn("change_details<<DELIMITER_", content)


class TestDispatcherAndCheckLog(unittest.TestCase):
    def test_schedule_selection_matches_configured_monitors(self):
        monitors = run_monitors.load_monitors("monitors.json")
        scheduled_ids = [
            m["id"]
            for m in run_monitors.select_monitors(monitors, schedule="0 13,17,21 * * *")
        ]
        self.assertEqual(
            scheduled_ids,
            ["alberta_petition", "bc_foi", "centurion", "ontario_cbl"],
        )

    def test_unknown_monitor_id_raises_value_error(self):
        monitors = run_monitors.load_monitors("monitors.json")
        with self.assertRaises(ValueError):
            run_monitors.select_monitors(monitors, monitor_id="typo_id")

    def test_duplicate_state_file_rejected_in_config(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "monitors.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "monitors": [
                            {"id": "m1", "name": "M1", "type": "text", "state_file": "same.json"},
                            {"id": "m2", "name": "M2", "type": "text", "state_file": "same.json"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                run_monitors.load_monitors(str(cfg_path))

    def test_mark_step_failure_overwrites_status_to_error(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            res_file = Path(tmpdir) / "res.json"
            res_file.write_text(
                json.dumps(
                    {
                        "id": "bc_foi",
                        "name": "B.C. FOI",
                        "status": "CHANGED",
                        "timestamp": "2026-11-30 04:00 PM EST",
                        "note": "1 New FOI Release(s)",
                        "exit_code": 0,
                    }
                ),
                encoding="utf-8",
            )
            run_monitors.mark_step_failure(str(res_file), monitor_id="bc_foi")
            updated = json.loads(res_file.read_text(encoding="utf-8"))
            self.assertEqual(updated["status"], "ERROR")
            self.assertIn("1 New FOI Release(s)", updated["note"])

    def test_run_single_monitor_records_error_result_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result_path = Path(tmpdir) / "res.json"
            mon = {
                "id": "bad_mon",
                "name": "Bad Monitor",
                "type": "text",
                "url": "https://example.com",
                "state_file": str(Path(tmpdir) / "state.json"),
            }
            with patch(
                "checkers.text.fetch_with_retries",
                side_effect=MonitorError("Network timeout", exit_code=2),
            ):
                exit_code = run_monitors.run_single_monitor(
                    mon, result_file=str(result_path)
                )
            self.assertEqual(exit_code, 2)
            res = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(res["status"], "ERROR")
            self.assertIn("Network timeout", res["note"])

    def test_update_check_log_merges_results_and_caps_history(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            results_dir = tmp / "results"
            results_dir.mkdir()
            (results_dir / "alberta.json").write_text(
                json.dumps(
                    {
                        "id": "alberta_petition",
                        "name": "Alberta Petition Financial Statement",
                        "status": "OK",
                        "timestamp": "2026-11-30 09:00 AM EST",
                        "note": "No changes (Due: September 3, 2026)",
                        "exit_code": 0,
                    }
                ),
                encoding="utf-8",
            )
            log_json = tmp / "check_log.json"
            log_md = tmp / "CHECK_LOG.md"
            log_json.write_text(
                json.dumps(
                    {
                        "latest": {},
                        "history": [
                            {
                                "id": f"old_{i}",
                                "name": "Old",
                                "status": "OK",
                                "timestamp": "2026-11-01 09:00 AM EST",
                                "note": "ok",
                            }
                            for i in range(105)
                        ],
                    }
                ),
                encoding="utf-8",
            )

            expected_matrix = json.dumps(
                {
                    "include": [
                        {"id": "alberta_petition", "name": "Alberta Petition Financial Statement"},
                        {"id": "ontario_cbl", "name": "Ontario Consumer Beware List (Ticket Sales)"},
                    ]
                }
            )
            log_data, md_text = run_monitors.update_check_log(
                monitors_path="monitors.json",
                results_dir=str(results_dir),
                expected_matrix_json=expected_matrix,
                log_json_path=str(log_json),
                log_md_path=str(log_md),
            )

            self.assertEqual(len(log_data["history"]), run_monitors.MAX_LOG_HISTORY)
            self.assertEqual(log_data["latest"]["alberta_petition"]["status"], "OK")
            self.assertEqual(log_data["latest"]["ontario_cbl"]["status"], "ERROR")
            self.assertIn("✅ OK", md_text)
            self.assertIn("❌ Error", md_text)
            self.assertIn("Due: September 3, 2026", md_text)


if __name__ == "__main__":
    unittest.main()
