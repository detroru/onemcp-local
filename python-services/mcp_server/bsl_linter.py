"""
BSL Language Server wrapper for static analysis of 1C code.
Adapted from 1c-checker project.
"""

import os
import json
import shutil
import asyncio
import tempfile
import logging
from typing import Dict, Any, List, Optional

logger = logging.getLogger(__name__)

MAX_CODE_SIZE_BYTES = 1 * 1024 * 1024  # 1 MB
ANALYSIS_TIMEOUT_SECONDS = 20  # Жёсткий лимит в рамках MCP 30s окна
REPORT_FILENAMES = [
    "bsl-language-server-report.json",
    "report.json",
    "bsl-json.json",
]


class BSLLinter:
    """
    Wrapper for bsl-language-server CLI.
    Provides static analysis of 1C (BSL) code against coding standards.
    """

    def __init__(self, server_path: Optional[str] = None):
        self.java_available = shutil.which("java") is not None
        self.server_path = server_path or os.environ.get("BSL_SERVER_PATH")
        self.is_jar = (
            self.server_path.lower().endswith(".jar")
            if self.server_path
            else False
        )

    def is_available(self) -> bool:
        """Check if BSL Language Server can be used."""
        if not self.java_available:
            return False
        if not self.server_path or not os.path.exists(self.server_path):
            return False
        return True

    async def analyze(self, code: str) -> Dict[str, Any]:
        """
        Analyze 1C code using BSL Language Server.

        Args:
            code: 1C (BSL) source code to analyze

        Returns:
            Dict with either diagnostics list or error info:
            {
                "diagnostics": [{severity, message, line, column, code}],
                "success": True
            }
            or
            {
                "error": "error message",
                "success": False
            }
        """
        if not self.java_available:
            return {
                "error": "Java (JRE/JDK) not found. BSL static analysis requires Java.",
                "success": False,
            }

        if not self.server_path or not os.path.exists(self.server_path):
            return {
                "error": "bsl-language-server not found. Set BSL_SERVER_PATH environment variable.",
                "success": False,
            }

        if len(code.encode("utf-8")) > MAX_CODE_SIZE_BYTES:
            return {
                "error": f"Code size exceeds limit of {MAX_CODE_SIZE_BYTES // 1024} KB.",
                "success": False,
            }

        with tempfile.TemporaryDirectory() as tmp_dir:
            src_dir = os.path.join(tmp_dir, "src")
            output_dir = os.path.join(tmp_dir, "out")
            os.makedirs(src_dir)
            os.makedirs(output_dir)

            # Write code to temporary BSL file
            file_path = os.path.join(src_dir, "Module.bsl")
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(code)

            try:
                # Build command
                if self.is_jar:
                    cmd = [
                        "java",
                        "-Dfile.encoding=UTF-8",
                        "-jar",
                        self.server_path,
                    ]
                else:
                    cmd = [self.server_path]

                cmd.extend([
                    "analyze",
                    "--srcDir", src_dir,
                    "--reporter", "json",
                    "--outputDir", output_dir,
                ])

                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

                try:
                    stdout, stderr = await asyncio.wait_for(
                        process.communicate(),
                        timeout=ANALYSIS_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    process.kill()
                    await process.communicate()
                    return {
                        "error": f"BSL analysis timed out after {ANALYSIS_TIMEOUT_SECONDS}s.",
                        "success": False,
                    }

                if process.returncode != 0:
                    err_msg = stderr.decode().strip() or stdout.decode().strip()
                    return {
                        "error": f"BSL Language Server exited with code {process.returncode}: {err_msg}",
                        "success": False,
                    }

                # Find report file directly in output_dir (no recursive walk needed)
                report_path = None
                for name in REPORT_FILENAMES:
                    candidate = os.path.join(output_dir, name)
                    if os.path.exists(candidate):
                        report_path = candidate
                        break

                if not report_path:
                    return {
                        "error": "Report file not found after analysis.",
                        "success": False,
                    }

                with open(report_path, "r", encoding="utf-8") as f:
                    report_data = json.load(f)

                diagnostics = self._parse_diagnostics(report_data)
                return {"diagnostics": diagnostics, "success": True}

            except Exception as e:
                logger.exception("BSL analysis error")
                return {"error": f"BSL analysis error: {str(e)}", "success": False}

    def _parse_diagnostics(self, report_data: Any) -> List[Dict[str, Any]]:
        """Parse BSL Language Server JSON report into normalized diagnostics."""
        diagnostics = []

        # Handle different report formats
        raw_diagnostics = []
        if isinstance(report_data, dict) and "fileinfos" in report_data:
            # Current format: {"fileinfos": [{"diagnostics": [...]}]}
            for file_report in report_data["fileinfos"]:
                if isinstance(file_report, dict) and "diagnostics" in file_report:
                    raw_diagnostics.extend(file_report["diagnostics"])
        elif isinstance(report_data, dict) and "diagnostics" in report_data:
            raw_diagnostics = report_data["diagnostics"]
        elif isinstance(report_data, list):
            for file_report in report_data:
                if isinstance(file_report, dict) and "diagnostics" in file_report:
                    raw_diagnostics.extend(file_report["diagnostics"])

        severity_map = {1: "Error", 2: "Warning", 3: "Information", 4: "Hint"}

        for d in raw_diagnostics:
            severity = d.get("severity", "Information")
            if isinstance(severity, int):
                severity = severity_map.get(severity, "Information")

            diagnostics.append({
                "severity": severity,
                "message": d.get("message", ""),
                "line": d.get("range", {}).get("start", {}).get("line", 0) + 1,
                "column": d.get("range", {}).get("start", {}).get("character"),
                "code": d.get("code"),
            })

        return diagnostics
