from __future__ import annotations

import ast
import shutil
import tempfile
import unittest
from pathlib import Path

SKILLS_ROOT = Path(__file__).resolve().parents[2]

SLICE_GROUPS = (
    (
        "oil-dev 约定解析",
        (
            "oil-govern/scripts/audit_repo.py",
            "oil-code-review/scripts/review_helper.py",
            "oil-explore/scripts/repo_map.py",
        ),
        "三个脚本各带一份逐字相同的副本",
        True,
        "_load_dev_profile",
    ),
    (
        "测试与构建入口发现",
        (
            "oil-explore/scripts/repo_map.py",
            "oil-govern/scripts/audit_repo.py",
        ),
        "测试与构建入口发现",
        False,
        "_collect_ci_run_steps",
    ),
)

WHOLE_FILE_GROUPS = (
    (
        "preferences.py",
        (
            "oil-explore/scripts/preferences.py",
            "oil-plan/scripts/preferences.py",
        ),
    ),
)


def _extract_slice(
    root: Path,
    group_name: str,
    rel_path: str,
    marker: str,
    include_marker: bool,
    end_func: str,
) -> str:
    path = root / rel_path
    if not path.is_file():
        raise AssertionError(f"[{group_name}] 缺少文件：{rel_path}")
    text = path.read_bytes().decode("utf-8")
    lines = text.splitlines(keepends=True)
    hits = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("#") and marker in ln]
    if len(hits) != 1:
        raise AssertionError(f"[{group_name}] {rel_path} 中起始注释「{marker}」应恰好出现 1 次，实际 {len(hits)} 次")
    start_idx = hits[0] if include_marker else hits[0] + 1
    tree = ast.parse(text, filename=rel_path)
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == end_func]
    if len(funcs) != 1:
        raise AssertionError(f"[{group_name}] {rel_path} 中顶层函数 {end_func} 应恰好出现 1 次，实际 {len(funcs)} 次")
    func = funcs[0]
    if func.end_lineno is None or func.lineno - 1 < start_idx:
        raise AssertionError(f"[{group_name}] {rel_path} 中函数 {end_func} 不在起始注释之后")
    snippet = "".join(lines[start_idx : func.end_lineno])
    if not snippet.strip():
        raise AssertionError(f"[{group_name}] {rel_path} 提取到的共用代码片段为空")
    return snippet


def _assert_equal_pair(group_name: str, left_rel: str, left: str | bytes, right_rel: str, right: str | bytes) -> None:
    if left == right:
        return
    if isinstance(left, str) and isinstance(right, str):
        left_lines = left.splitlines(keepends=True)
        right_lines = right.splitlines(keepends=True)
        for idx, (a, b) in enumerate(zip(left_lines, right_lines), start=1):
            if a != b:
                detail = f"（第 {idx} 行起不同：{a!r} != {b!r}）"
                break
        else:
            extra_at = min(len(left_lines), len(right_lines)) + 1
            detail = f"（第 {extra_at} 行起不同：行数 {len(left_lines)} != {len(right_lines)}）"
    else:
        assert isinstance(left, bytes) and isinstance(right, bytes)
        pos = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), min(len(left), len(right)))
        line_no = left[:pos].count(b"\n") + 1
        if pos < len(left) and pos < len(right):
            len_note = f"，字节长度 {len(left)} != {len(right)}" if len(left) != len(right) else ""
            detail = f"（第 {line_no} 行、字节偏移 {pos} 起不同：0x{left[pos]:02x} != 0x{right[pos]:02x}{len_note}）"
        else:
            detail = f"（第 {line_no} 行、字节偏移 {pos} 起不同：字节长度 {len(left)} != {len(right)}）"
    raise AssertionError(f"[{group_name}] 不一致：{left_rel} 与 {right_rel} 不同{detail}")


def check_slice_group(
    root: Path,
    group_name: str,
    rel_paths: tuple[str, ...],
    marker: str,
    include_marker: bool,
    end_func: str,
) -> None:
    extracted = [
        (rel, _extract_slice(root, group_name, rel, marker, include_marker, end_func))
        for rel in rel_paths
    ]
    base_rel, base_text = extracted[0]
    for rel, text in extracted[1:]:
        _assert_equal_pair(group_name, base_rel, base_text, rel, text)


def check_whole_file_group(root: Path, group_name: str, rel_paths: tuple[str, ...]) -> None:
    loaded: list[tuple[str, bytes]] = []
    for rel in rel_paths:
        path = root / rel
        if not path.is_file():
            raise AssertionError(f"[{group_name}] 缺少文件：{rel}")
        data = path.read_bytes()
        if not data:
            raise AssertionError(f"[{group_name}] {rel} 文件为空")
        loaded.append((rel, data))
    base_rel, base_data = loaded[0]
    for rel, data in loaded[1:]:
        _assert_equal_pair(group_name, base_rel, base_data, rel, data)


def _copy_shared_files(dst: Path) -> None:
    rels = {rel for _, paths, *_ in SLICE_GROUPS for rel in paths} | {
        rel for _, paths in WHOLE_FILE_GROUPS for rel in paths
    }
    for rel in rels:
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SKILLS_ROOT / rel, target)


def _mutate_slice_end_func(path: Path, end_func: str) -> None:
    text = path.read_bytes().decode("utf-8")
    tree = ast.parse(text, filename=str(path))
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == end_func]
    if len(funcs) != 1:
        raise AssertionError(f"测试前提不成立：{path} 中顶层函数 {end_func} 应恰好出现 1 次，实际 {len(funcs)} 次")
    lines = text.splitlines(keepends=True)
    idx = funcs[0].lineno - 1
    if "def " not in lines[idx]:
        raise AssertionError(f"测试前提不成立：{path}:{idx + 1} 不是 def 行")
    lines[idx] = lines[idx].replace("def ", "def  ", 1)
    path.write_bytes("".join(lines).encode("utf-8"))


def _mutate_first_ascii_byte(path: Path) -> None:
    data = bytearray(path.read_bytes())
    for i, b in enumerate(data):
        if 0x21 <= b <= 0x7E:
            data[i] = ord("?") if b == ord("!") else ord("!")
            path.write_bytes(bytes(data))
            return
    raise AssertionError(f"测试前提不成立：{path} 中没有可修改的 ASCII 字节")


def _remove_marker_comment(path: Path, marker: str) -> None:
    lines = path.read_bytes().decode("utf-8").splitlines(keepends=True)
    hits = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("#") and marker in ln]
    if len(hits) != 1:
        raise AssertionError(f"测试前提不成立：{path} 中起始注释「{marker}」应恰好出现 1 次，实际 {len(hits)} 次")
    del lines[hits[0]]
    path.write_bytes("".join(lines).encode("utf-8"))


class SharedCodeSyncTest(unittest.TestCase):
    def test_repo_shared_code_groups_match(self) -> None:
        for spec in SLICE_GROUPS:
            check_slice_group(SKILLS_ROOT, *spec)
        for spec in WHOLE_FILE_GROUPS:
            check_whole_file_group(SKILLS_ROOT, *spec)

    def test_detects_single_char_drift_in_each_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_shared_files(root)

            # Group 1: oil-dev 约定解析
            g1_spec = SLICE_GROUPS[0]
            _mutate_slice_end_func(root / g1_spec[1][1], g1_spec[4])
            with self.assertRaises(AssertionError) as ctx1:
                check_slice_group(root, *g1_spec)
            self.assertIn(g1_spec[0], str(ctx1.exception))
            self.assertIn(g1_spec[1][0], str(ctx1.exception))
            self.assertIn(g1_spec[1][1], str(ctx1.exception))

            # Group 2: 测试与构建入口发现
            g2_spec = SLICE_GROUPS[1]
            _mutate_slice_end_func(root / g2_spec[1][1], g2_spec[4])
            with self.assertRaises(AssertionError) as ctx2:
                check_slice_group(root, *g2_spec)
            self.assertIn(g2_spec[0], str(ctx2.exception))
            self.assertIn(g2_spec[1][0], str(ctx2.exception))
            self.assertIn(g2_spec[1][1], str(ctx2.exception))

            # Group 3: preferences.py（等长改 1 字节，同时验证失败信息指出偏移而非「长度不同」）
            g3_spec = WHOLE_FILE_GROUPS[0]
            _mutate_first_ascii_byte(root / g3_spec[1][1])
            with self.assertRaises(AssertionError) as ctx3:
                check_whole_file_group(root, *g3_spec)
            msg3 = str(ctx3.exception)
            self.assertIn(g3_spec[0], msg3)
            self.assertIn(g3_spec[1][0], msg3)
            self.assertIn(g3_spec[1][1], msg3)
            self.assertIn("第 ", msg3)
            self.assertIn("字节偏移", msg3)
            self.assertNotIn("长度不同", msg3)

    def test_missing_marker_comment_fails_instead_of_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_shared_files(root)
            g1_spec = SLICE_GROUPS[0]
            _remove_marker_comment(root / g1_spec[1][2], g1_spec[2])
            with self.assertRaises(AssertionError) as ctx:
                check_slice_group(root, *g1_spec)
            self.assertIn(g1_spec[0], str(ctx.exception))
            self.assertIn(g1_spec[1][2], str(ctx.exception))
            self.assertIn("起始注释", str(ctx.exception))

    def test_missing_file_or_function_fails_instead_of_skipping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _copy_shared_files(root)
            (root / "oil-plan/scripts/preferences.py").unlink()
            with self.assertRaises(AssertionError) as ctx_file:
                check_whole_file_group(root, *WHOLE_FILE_GROUPS[0])
            self.assertIn("preferences.py", str(ctx_file.exception))
            self.assertIn("oil-plan/scripts/preferences.py", str(ctx_file.exception))

            _mutate_slice_end_func(root / SLICE_GROUPS[1][1][1], SLICE_GROUPS[1][4])
            # Delete end_func by renaming its def line using only the function name boundary
            g2_target = root / SLICE_GROUPS[1][1][1]
            g2_text = g2_target.read_bytes().decode("utf-8")
            g2_fn = SLICE_GROUPS[1][4]
            g2_target.write_bytes(g2_text.replace(f"def  {g2_fn}(", f"def _renamed_{g2_fn}(", 1).encode("utf-8"))
            with self.assertRaises(AssertionError) as ctx_fn:
                check_slice_group(root, *SLICE_GROUPS[1])
            self.assertIn("测试与构建入口发现", str(ctx_fn.exception))
            self.assertIn("_collect_ci_run_steps", str(ctx_fn.exception))


if __name__ == "__main__":
    unittest.main()
