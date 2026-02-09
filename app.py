from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict
from urllib.parse import parse_qs, urlparse

from admission_service import AdmissionService, parsed_files_from_payload


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "db" / "admissions.db"
REPORTS_DIR = BASE_DIR / "reports"
INDEX_FILE = BASE_DIR / "index.html"

SERVICE = AdmissionService(DB_PATH)


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "AdmissionsAnalyzer/1.0"

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        try:
            if path in {"/", "/index.html"}:
                return self._send_file(INDEX_FILE, content_type="text/html; charset=utf-8")

            if path == "/api/health":
                return self._send_json({"ok": True})

            if path == "/api/days":
                return self._send_json({"days": SERVICE.list_loaded_days()})

            if path == "/api/applicants":
                day = self._get_query(query, "day")
                program = self._get_query(query, "program", "ALL")
                consent = self._get_query(query, "consent", "all")
                sort_by = self._get_query(query, "sort_by", "total_score")
                sort_dir = self._get_query(query, "sort_dir", "desc")
                priority = self._to_int(self._get_query(query, "priority"))
                min_total = self._to_int(self._get_query(query, "min_total"))
                max_total = self._to_int(self._get_query(query, "max_total"))
                limit = self._to_int(self._get_query(query, "limit"), 200) or 200
                offset = self._to_int(self._get_query(query, "offset"), 0) or 0

                payload = SERVICE.query_applicants(
                    day=day,
                    program=program,
                    consent=consent,
                    min_total=min_total,
                    max_total=max_total,
                    priority=priority,
                    sort_by=sort_by,
                    sort_dir=sort_dir,
                    limit=limit,
                    offset=offset,
                )
                return self._send_json(payload)

            if path == "/api/summary":
                day = self._get_query(query, "day")
                return self._send_json(SERVICE.get_summary(day))

            if path == "/api/passing":
                day = self._get_query(query, "day")
                return self._send_json(SERVICE.calculate_admission(day))

            if path == "/api/passing-dynamics":
                return self._send_json(SERVICE.get_passing_dynamics())

            if path == "/api/report":
                day = self._get_query(query, "day")
                pdf_bytes, file_name = SERVICE.build_report(day, REPORTS_DIR)
                return self._send_bytes(
                    pdf_bytes,
                    content_type="application/pdf",
                    status=HTTPStatus.OK,
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="{file_name}"'
                    },
                )

            self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._handle_error(exc)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            payload = self._read_json_body()

            if path == "/api/clear-db":
                if payload.get("confirm") is not True:
                    raise ValueError("Confirmation is required")
                result = SERVICE.clear_database()
                return self._send_json(
                    {
                        "message": "Database cleared",
                        "result": result,
                    }
                )

            if path == "/api/import-files":
                day = str(payload.get("day", "")).strip()
                files = parsed_files_from_payload(payload)
                result = SERVICE.import_day(day=day, files=files, source="upload-json")
                return self._send_json(
                    {
                        "message": "Files imported",
                        "result": result,
                        "summary": SERVICE.get_summary(day),
                    }
                )

            self._send_json({"error": "Not Found"}, status=HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._handle_error(exc)

    def _get_query(self, query: Dict[str, list], name: str, default: Any = None) -> Any:
        values = query.get(name)
        if not values:
            return default
        return values[0]

    def _to_int(self, value: Any, default: Any = None) -> Any:
        if value is None or value == "":
            return default
        try:
            return int(value)
        except Exception:
            return default

    def _read_json_body(self) -> dict:
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length <= 0:
            return {}
        raw = self.rfile.read(content_length)
        if not raw:
            return {}
        body = raw.decode("utf-8").strip()
        if not body:
            return {}
        return json.loads(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        data = path.read_bytes()
        self._send_bytes(data, content_type=content_type)

    def _send_json(self, payload: object, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send_bytes(_json_bytes(payload), "application/json; charset=utf-8", status)

    def _send_bytes(
        self,
        payload: bytes,
        content_type: str,
        status: HTTPStatus = HTTPStatus.OK,
        extra_headers: Dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _handle_error(self, exc: Exception) -> None:
        self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    def log_message(self, format: str, *args: object) -> None:
        return


def run_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    server = ThreadingHTTPServer((host, port), Handler)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
