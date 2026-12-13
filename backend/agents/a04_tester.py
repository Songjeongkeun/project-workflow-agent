"""A04 테스트: 옆 폴더 A04(test-agent)를 Orbit의 test(ctx, phase, sha, url) 약속(agents/schemas.py)에 맞춰 부른다.

A04 순서 (배포 전 검사만): 테스트 계획(T01) -> 테스트 코드 작성(T02) -> 테스트 파일 병합·커밋(T03) -> pytest 실행·집계(T04).
- 완료 조건은 A04가 기획서에서 다시 만들지 않고, Orbit이 확정한 완료 조건(ctx["criteria"])을 그대로 쓴다.
- A04는 자기 workspace 서버를 띄우는데, 여기서는 그 대신 _Workspace가 같은 도구 이름으로 답한다.
  USE_WORKSPACE=true면 Orbit workspace 서버로 보내고(tool_calls 기록), 아니면 작업 공간 git에 직접 쓴다 (A03 어댑터와 같은 방식).
- pytest는 ORBIT_A04_USE_CONTAINER=true면 컨테이너(orbit-runner)에서 실행한다 (설치만 네트워크, 테스트는 네트워크 없이).
  화면 테스트가 Playwright를 쓰면 테스트 전에 프런트를 빌드한다. 브라우저는 이미지에 들어 있다.
  false면 A04 코드대로 이 서버에서 직접 실행한다 (후보 커밋을 임시 폴더에 풀고 Orbit 백엔드의 Python으로 실행).
- 배포 뒤에는 다시 검사하지 않는다. A05가 띄운 서비스의 응답과 커밋을 확인한다.
- 모델은 ORBIT_A04_PROVIDER로 고른다.
  anthropic(기본): ANTHROPIC_API_KEY로 Claude. 모델 이름: ORBIT_A04_MODEL > ANTHROPIC_MODEL > claude-opus-5-5
  google_genai: GOOGLE_API_KEY로 Gemini. 모델 이름: ORBIT_A04_MODEL > GOOGLE_MODEL (기본값 없음, 꼭 정한다)
  A04 폴더의 MODEL_PROVIDER와 create_configured_model_call은 A04를 혼자 돌릴 때 쓰는 것이라 여기서는 쓰지 않는다.
"""

import asyncio
import json
import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import config
import xml.etree.ElementTree as ET
from agents import stubs
from workspace_server import gitops, sandbox
from workspace_server.guards import workspace_dir

STATE_DIR = config.DATA_DIR / "test_agent"

# A04 폴더는 이 파일 옆(backend/agents/A04)에 있다. A04는 상대 import를 써서 agents.A04 패키지로 그대로 불러온다
from agents.A04.generation import NewTestFile, analyze_test_failures, commit_test_drafts,  generate_test_drafts, run_candidate_tests, summarize_test_results  # noqa: E402
from agents.A04.planning import build_test_plan, extract_tech_spec  # noqa: E402
from agents.A04.schemas import parse_acceptance_criteria  # noqa: E402

DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 32000           # 테스트 파일 전체를 다시 쓰는 병합 응답이 길 수 있다 (Claude는 스트리밍으로 받는다)
GEMINI_TIMEOUT_MS = 600_000  # Gemini 한 번 호출의 최대 대기 시간
# Gemini가 붐빌 때(503) 등 잠깐 뒤 다시 하면 되는 오류는 자동으로 다시 보낸다.
# A04는 오류 한 번에 실행 전체를 실패로 끝내므로, 여기서 넘긴다 (2초부터 두 배씩, 최대 30초 간격, 처음 포함 6번)
GEMINI_RETRY = dict(attempts=6, initial_delay=2.0, max_delay=30.0, exp_base=2.0, jitter=1.0,
                    http_status_codes=[429, 500, 502, 503])
CONTEXT_LIMIT = 120_000      # 테스트 작성에 참고로 넘길 소스 글자 수 상한
SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".json", ".toml", ".cfg", ".ini", ".md", ".txt", ".yml", ".yaml", ".sql", ".html", ".css"}


# ── 모델 ─────────────────────────────────────────────────
class _Model:
    """A04가 쓰는 call_model(prompt) -> str. 토큰 사용량을 모아 Orbit에 넘긴다."""

    def __init__(self):
        self.provider = config.A04_PROVIDER
        self.usage = {"input_tokens": 0, "output_tokens": 0}
        if self.provider == "anthropic":
            import anthropic

            self.client = anthropic.Anthropic()
            self.model = os.getenv("ORBIT_A04_MODEL", "").strip() or os.getenv("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL
        elif self.provider == "google_genai":
            from google import genai
            from google.genai import types

            self.model = os.getenv("ORBIT_A04_MODEL", "").strip() or os.getenv("GOOGLE_MODEL", "").strip()
            missing = [k for k, v in (("GOOGLE_API_KEY", os.getenv("GOOGLE_API_KEY", "").strip()), ("ORBIT_A04_MODEL 또는 GOOGLE_MODEL", self.model)) if not v]
            if missing:
                raise Exception(f"A04를 Gemini로 쓰려면 .env에 값을 넣어야 합니다: {', '.join(missing)}")
            # 테스트 파일 전체를 다시 쓰는 응답은 몇 분 걸릴 수 있다 (timeout 단위: 밀리초)
            self.client = genai.Client(http_options=types.HttpOptions(
                timeout=GEMINI_TIMEOUT_MS, retry_options=types.HttpRetryOptions(**GEMINI_RETRY)))
            self.config = types.GenerateContentConfig(max_output_tokens=MAX_TOKENS)
        else:
            raise Exception(f"ORBIT_A04_PROVIDER는 anthropic 또는 google_genai여야 합니다: {self.provider}")

    def __call__(self, prompt: str) -> str:
        text = self._claude(prompt) if self.provider == "anthropic" else self._gemini(prompt)
        return _unwrap(text, self.model)

    def _claude(self, prompt: str) -> str:
        with self.client.messages.stream(
            model=self.model, max_tokens=MAX_TOKENS, messages=[{"role": "user", "content": prompt}],
        ) as stream:
            msg = stream.get_final_message()
        self.usage["input_tokens"] += msg.usage.input_tokens
        self.usage["output_tokens"] += msg.usage.output_tokens
        if msg.stop_reason == "max_tokens":
            raise Exception(f"A04 모델 응답이 길이 한도({MAX_TOKENS})에서 잘렸습니다.")
        if msg.stop_reason == "refusal":
            raise Exception("A04 모델이 요청을 거절했습니다.")
        return "".join(b.text for b in msg.content if b.type == "text")

    def _gemini(self, prompt: str) -> str:
        resp = self.client.models.generate_content(model=self.model, contents=prompt, config=self.config)
        u = resp.usage_metadata
        if u:
            self.usage["input_tokens"] += u.prompt_token_count or 0
            # 생각(thinking) 토큰도 출력으로 과금된다
            self.usage["output_tokens"] += (u.candidates_token_count or 0) + (u.thoughts_token_count or 0)
        if not resp.candidates:
            reason = resp.prompt_feedback.block_reason if resp.prompt_feedback else None
            raise Exception(f"A04 모델이 요청을 거절했습니다. ({reason})")
        finish = resp.candidates[0].finish_reason
        if finish and finish.name == "MAX_TOKENS":
            raise Exception(f"A04 모델 응답이 길이 한도({MAX_TOKENS})에서 잘렸습니다.")
        if finish and finish.name not in ("STOP", "FINISH_REASON_UNSPECIFIED"):
            raise Exception(f"A04 모델 응답이 중간에 멈췄습니다. ({finish.name})")
        return resp.text or ""


def _unwrap(text: str, model: str) -> str:
    text = text.strip()
    # A04 create_model_call과 같이, 응답 전체를 감싼 코드 블록은 벗긴다
    lines = text.splitlines()
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1] == "```":
        text = "\n".join(lines[1:-1]).strip()
    if not text:
        raise Exception(f"A04 모델({model})의 응답이 비어 있습니다.")
    return text


# ── workspace 도구 (A04가 기대하는 모양으로 답한다) ─────────────────────
class _Workspace:
    """A04의 call_workspace(client, 도구, 인자)가 부르는 client.call_tool을 흉내 낸다.

    A04가 쓰는 도구: list_files, read_file, write_file, git_diff, git_commit
    """

    def __init__(self, run_id: int, root: Path):
        self.run_id, self.root = run_id, root
        self.remote = None
        if config.USE_WORKSPACE:
            from integrations.workspace import Workspace

            self.remote = Workspace(run_id, "A04")

    async def call_tool(self, name: str, arguments: dict):
        try:
            content = await asyncio.to_thread(getattr(self, "_" + name), **arguments)
        except Exception as e:  # A04는 is_error면 "Workspace 호출에 실패했습니다"로 멈춘다. 원인은 따로 남긴다
            self.last_error = f"{name}: {e}"
            return SimpleNamespace(is_error=True, structured_content=None)
        return SimpleNamespace(is_error=False, structured_content=content)

    def _path(self, path: str) -> Path:
        p = PurePosixPath(path)
        if p.is_absolute() or ".." in p.parts or "\\" in path or ":" in path:
            raise ValueError(f"작업 공간 밖 경로입니다: {path}")
        return self.root / p

    def _list_files(self, directory: str = ".") -> dict:
        if self.remote:
            files = self.remote.list_files(directory)["files"]
            return {"files": files, "truncated": len(files) >= 500}  # Orbit 서버는 500개까지만 준다
        files = gitops.git(self.root, "ls-files", "--cached", "--others", "--exclude-standard", "--", directory).splitlines()
        return {"files": files, "truncated": False}

    def _read_file(self, path: str) -> dict:
        if self.remote:
            return {"content": self.remote.read_file(path)["content"]}
        return {"content": self._path(path).read_text(encoding="utf-8", errors="replace")}

    def _write_file(self, path: str, content: str) -> dict:
        if self.remote:
            self.remote.write_file(path, content)
        else:
            p = self._path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8", newline="\n")
        return {"path": path}

    def _git_diff(self) -> dict:
        if self.remote:
            d = self.remote.diff()
            return {"diff": d.get("diff", ""), "untracked": [], "truncated": False}  # 서버 diff는 새 파일도 포함한다
        untracked = gitops.git(self.root, "ls-files", "--others", "--exclude-standard").splitlines()
        return {"diff": gitops.git(self.root, "diff"), "untracked": untracked, "truncated": False}

    def _git_commit(self, message: str, feature_ids: list[str], paths: list[str]) -> dict:
        # Orbit 커밋 규칙: run-<실행ID>와 기능 ID(FEAT-001)가 들어가야 한다 (guards.check_commit_message)
        msg = f"run-{self.run_id} {' '.join(feature_ids)} {A04_COMMIT}"
        for p in paths:
            self._path(p)
        # 지난 회차와 같은 테스트를 다시 쓴 경우: 바뀐 것이 없으면 커밋하지 않고 지금 커밋을 쓴다
        if not gitops.git(self.root, "status", "--porcelain", "--", *paths):
            return {"sha": gitops.git(self.root, "rev-parse", "HEAD")}
        if self.remote:
            return {"sha": self.remote.commit(msg)}
        for p in paths:
            self._path(p)
        gitops.git(self.root, "add", "--", *paths)
        gitops.git(self.root, "-c", "user.name=Orbit A04", "-c", "user.email=a04@orbit.local", "commit", "-m", msg)
        return {"sha": gitops.git(self.root, "rev-parse", "HEAD")}


# ── 입력 준비 ─────────────────────────────────────────────


def _included(planning: dict) -> dict[str, dict]:
    """출시에 포함된 기능 {id: 기능}"""
    feats = (planning.get("release_scope") or {}).get("features") or []
    return {f["id"]: f for f in feats if f.get("id") and f.get("included_in_release", f.get("included", True)) is not False}


def _criteria(ctx: dict, included: dict) -> list[dict]:
    """Orbit 완료 조건 중 출시 포함 기능의 것만. A04 형식 검사를 통과해야 한다."""
    keys = ("id", "feature_id", "kind", "condition", "source", "origin", "required")
    rows = [{k: c.get(k) for k in keys} for c in ctx["criteria"] if c.get("feature_id") in included]
    return parse_acceptance_criteria(rows)


def _tech_spec(planning: dict, spec: dict | None) -> str:
    """기획서의 기술 정보 + A03 기술 명세 (API 이름 등). 작업 계획 원문은 길어서 뺀다."""
    parts = [extract_tech_spec(planning)]
    if spec:
        slim = {k: v for k, v in spec.items() if k not in ("work_plan", "base_sha", "spec_problems")}
        parts.append("A03 기술 명세:\n" + json.dumps(slim, ensure_ascii=False, indent=2))
    return "\n\n".join(parts)


A04_PREFIX = "test_a04_"


def _own_test_files(plan: dict) -> dict:
    """A04 테스트를 완료 조건마다 따로, A03 테스트와 다른 파일에 쓴다 (AC-001-02 -> tests/test_a04_ac_001_02.py).

    한 파일에 초안이 둘 이상이면 A04는 모델에게 파일을 합치게 하고, 합친 함수가 초안과 한 글자라도 다르면 멈춘다
    (agents/A04/generation.py merge_test_file). 파일마다 초안이 하나면 모델 없이 초안을 그대로 쓴다.
    """
    used: set[str] = set()
    for item in plan["items"]:
        folder = PurePosixPath(item["test_file"]).parent
        stem = A04_PREFIX + "".join(c if c.isalnum() else "_" for c in str(item["ac_id"]).lower())
        name, n = stem, 2
        while name in used:  # 한 완료 조건에 테스트가 둘 이상이면 _2, _3을 붙인다
            name, n = f"{stem}_{n}", n + 1
        used.add(name)
        item["test_file"] = str(folder / f"{name}.py")
    return plan


def _stale_test_files(root: Path, plan: dict) -> list[str]:
    """지난 회차에 A04가 쓴 테스트 파일 가운데 이번 계획에 없는 것 (예전 이름 tests/test_a04_auth.py 등)."""
    keep = {item["test_file"] for item in plan["items"]}
    files = gitops.git(root, "ls-files", "--", f"*{A04_PREFIX}*.py").splitlines()
    return sorted(p for p in files if PurePosixPath(p).name.startswith(A04_PREFIX) and p not in keep)



def _commit_tests(ws, root: Path, sha: str, criteria: list, plan: dict, drafts: list, model) -> str:
    """테스트 초안을 작업 공간에 쓰고 커밋한 SHA를 돌려준다 (A04의 commit_test_drafts)."""
    # 지난 회차(수정 반복)의 A04 파일은 이번 계획으로 새로 쓴다. 비워 두면 병합 대신 새 파일처럼 작성된다
    for path in sorted({item["test_file"] for item in plan["items"]}):
        if (root / path).is_file():
            ws._write_file(path, "")
    # 이번 계획에 없는 지난 회차 A04 파일은 비워서 같이 커밋한다 (남겨 두면 옛 테스트가 다시 돈다)
    stale = _stale_test_files(root, plan)
    for path in stale:
        ws._write_file(path, "")
    try:
        return asyncio.run(commit_test_drafts(ws, sha, criteria, drafts, model,
                                              new_files={p: NewTestFile("", ()) for p in stale}))
    except RuntimeError as e:
        raise Exception(f"{e} ({getattr(ws, 'last_error', '')})") from None

def _repo_context(root: Path, sha: str, spec: dict | None) -> str:
    """테스트 작성에 참고할 소스: A03이 계획한 파일을 후보 커밋에서 읽는다 (상한까지)."""
    planned = (spec or {}).get("planned_paths") or []
    in_commit = set(gitops.git(root, "ls-tree", "-r", "--name-only", sha).splitlines())
    paths = [p for p in planned if p in in_commit and PurePosixPath(p).suffix.lower() in SOURCE_SUFFIXES]
    if not paths:  # 계획 기록이 없으면 커밋의 소스 파일 전체
        paths = sorted(p for p in in_commit if PurePosixPath(p).suffix.lower() in SOURCE_SUFFIXES)

    parts, size, skipped = [], 0, []
    for p in paths:
        text = gitops.git(root, "show", f"{sha}:{p}")
        if size + len(text) > CONTEXT_LIMIT:
            skipped.append(p)
            continue
        parts.append(f"파일 {p}\n{text}")
        size += len(text)
    if skipped:
        parts.append("(분량 때문에 넣지 못한 파일: " + ", ".join(skipped) + ")")
    return "\n\n".join(parts)


def _save(run_id: int, name: str, data) -> Path:
    folder = STATE_DIR / f"run{run_id}"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _git_exclude(root: Path, patterns: list[str]) -> None:
    """작업 공간의 .git/info/exclude에 없는 패턴을 더한다."""
    exclude = root / ".git" / "info" / "exclude"
    have = set((exclude.read_text(encoding="utf-8") if exclude.exists() else "").split())
    missing = [p for p in patterns if p not in have]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as f:
            f.write("\n" + "\n".join(missing) + "\n")


FRONTEND_DIRS = (".", "frontend")  # sandbox.NEEDS_NETWORK에 이 위치의 npm install이 있다


def _frontends_to_build(root: Path) -> list[str]:
    """Playwright를 쓰는 테스트가 있으면, build 스크립트가 있는 프런트 폴더 목록."""
    tests = [p for p in root.rglob("test*.py") if ".orbit" not in p.parts and "node_modules" not in p.parts]
    if not any("playwright" in p.read_text(encoding="utf-8", errors="replace") for p in tests):
        return []
    found = []
    for d in FRONTEND_DIRS:
        try:
            pkg = json.loads((root / d / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(pkg, dict) and "build" in (pkg.get("scripts") or {}):
            found.append(d)
    return found


def _npm(folder: str, *args: str) -> list[str]:
    return ["npm", *args] if folder == "." else ["npm", *args, "--prefix", folder]

REPORT = ".orbit/junit.xml"
def _run_in_docker(root: Path, project_id: int, sha: str) -> tuple[dict, str | None]:
    """run_candidate_tests와 같은 모양(status, sha, exit_code, log, message)으로 컨테이너 실행 결과 생성"""
    frontends = _frontends_to_build(root)
    try:
        return _docker_steps(root, project_id, sha, frontends)
    finally:
        _remove_build_outputs(root, frontends)


def _remove_build_outputs(root: Path, frontends: list[str]) -> None:
    """프런트 빌드로 생긴 node_modules·dist를 지운다 (git이 무시하는 것만).

    남겨 두면 A03 수정이 작업 공간의 파일 목록(앞 500개까지, agents/code_agent/workspace.py)을 node_modules로 채워
    frontend/src 같은 실제 소스를 고칠 수 없는 파일로 본다.
    """
    paths = [p for d in frontends for p in (("node_modules", "dist") if d == "." else (f"{d}/node_modules", f"{d}/dist"))]
    if paths:
        gitops.git(root, "clean", "-fdXq", "--", *paths)


def _docker_steps(root: Path, project_id: int, sha: str, frontends: list[str]) -> tuple[dict, str | None]:
    result = {"status": "execution_error", "sha": sha, "exit_code": None, "log": "", "report_path": None, "message": None}

    # 실행 중에 생기는 파일은 커밋되지 않게 git에서 뺀다 (A05가 add -A로 올리지 않게)
    built = ["node_modules/"] + ["/dist/" if d == "." else f"/{d}/dist/" for d in frontends] if frontends else []
    _git_exclude(root, [".orbit/", *built])

    report = root / REPORT
    report.unlink(missing_ok=True)
    logs = []

    # 1) 의존성 설치
    if (root / "requirements.txt").is_file():
        r = sandbox.run(root, project_id, ["pip", "install", "-r", "requirements.txt"])
        logs.append(r["stdout"] + r["stderr"])
        if r["timed_out"] or r["exit_code"] != 0:
            result.update(log="\n".join(logs)[-16 * 1024:], message="의존성 설치에 실패했습니다.")
            return result, None

    # 2) 화면 테스트(Playwright)가 쓸 프런트 빌드. 테스트는 네트워크 없이 돌아 그 안에서 npm install을 못 한다.
    #    빌드가 실패해도 멈추지 않는다: API 테스트는 돌고, 화면 테스트는 실패로 남는다
    for d in frontends:
        for args in (_npm(d, "install"), _npm(d, "run", "build")):
            r = sandbox.run(root, project_id, args)
            logs.append(r["stdout"] + r["stderr"])
            if r["timed_out"] or r["exit_code"] != 0:
                logs.append(f"[Orbit] 프런트 빌드 실패: {' '.join(args)}")
                break

    # 3) 테스트. 불러오지 못한 테스트 파일이 있어도 나머지는 돌린다 (그 파일은 오류로 집계)
    r = sandbox.run(root, project_id, ["python3", "-m", "pytest", "-p", "no:cacheprovider",
                                       "--continue-on-collection-errors", f"--junitxml={REPORT}"])
    logs.append(r["stdout"] + r["stderr"])
    result["log"] = "\n".join(logs)[-16 * 1024:]
    if r["timed_out"]:
        result.update(status="timed_out", message="컨테이너 실행 시간이 초과되었습니다.")
        return result, None
    result.update(status="exited", exit_code=r["exit_code"])

    # JUnit 읽기
    if report.is_file() and not report.is_symlink() and report.stat().st_size <= 2 * 1024 * 1024:
        return result, report.read_text(encoding="utf-8")
    return result, None

def _run_tests(root: Path, project_id: int, sha: str) -> tuple[dict, str | None]:
    if config.A04_USE_CONTAINER:
        return _run_in_docker(root, project_id, sha)
    return run_candidate_tests(root, sha)
# ── 실행 ─────────────────────────────────────────────────


def test(ctx: dict, phase: str, sha: str, url: str | None = None) -> dict:
    if phase != "pre":
        # 배포 후 검사는 완료 조건별 검사 함수가 있어야 해서 아직 임시 에이전트를 쓴다
        return stubs.test(ctx, phase, sha, url)
    return _pre(ctx, sha)


def answer(question: str, report: dict) -> str:
    """검사 결과에 대한 질문에 답한다. 검사 기록에 있는 사실만 쓴다."""
    return _Model()(
        "당신은 테스트 담당 에이전트입니다. 아래 검사 기록만 보고 팀원의 질문에 한국어로 답하세요.\n"
        "개발을 모르는 사람도 알 수 있게 두세 문장으로 쓰고, 기록에 없는 것은 모른다고 하세요. 마크다운은 쓰지 마세요.\n\n"
        f"완료 조건:\n{json.dumps(report['features'], ensure_ascii=False)}\n\n"
        f"회차별 결과:\n{json.dumps(report['rounds'], ensure_ascii=False)}\n\n"
        f"마지막 검사 기록:\n{report['evidence']}\n\n"
        "지금까지 나눈 말:\n" + "\n".join(report["history"]) + f"\n\n질문: {question}"
    )


test.__test__ = False  # pytest가 테스트 함수로 보지 않게


A04_COMMIT = "A04 완료 조건 테스트 추가"  # _git_commit 메시지 끝. 지난 시도가 남긴 커밋을 알아보는 데 쓴다


def _back_to_candidate(root: Path, sha: str) -> None:
    """작업 공간을 검사할 후보 커밋으로 맞춘다.

    A04가 테스트를 커밋한 뒤(예: 실패 분석 중 모델 오류) 멈췄다가 다시 시도하면,
    HEAD가 후보 위에 쌓인 A04 커밋에 있고 쓰다 만 파일이 남아 있을 수 있다. 그 경우만 되돌린다.
    A04가 만든 것이 아닌 커밋이 있으면 누가 작업 공간을 바꾼 것이므로 멈춘다.
    """
    head = gitops.git(root, "rev-parse", "HEAD")
    if head != sha:
        try:
            gitops.git(root, "merge-base", "--is-ancestor", sha, head)
            subjects = gitops.git(root, "log", "--format=%s", f"{sha}..{head}").splitlines()
        except RuntimeError:
            subjects = []
        if not subjects or not all(s.endswith(A04_COMMIT) for s in subjects):
            raise Exception(f"작업 공간이 검사할 후보 커밋({sha[:12]})에 있지 않습니다.")
    if head != sha or gitops.git(root, "status", "--porcelain"):
        gitops.git(root, "reset", "--hard", sha)
        gitops.git(root, "clean", "-fd")  # .orbit/ 같은 무시 파일은 남긴다


def _pre(ctx: dict, sha: str) -> dict:
    pid, run_id = ctx["project_id"], ctx["run_id"]
    root = workspace_dir(pid)
    sha = gitops.git(root, "rev-parse", sha)  # A04는 전체 SHA만 받는다
    _back_to_candidate(root, sha)

    planning = ctx["planning"]
    included = _included(planning)
    criteria = _criteria(ctx, included)
    behaviors = {fid: f["behavior_and_value"] for fid, f in included.items() if isinstance(f.get("behavior_and_value"), str)}
    tech_spec = _tech_spec(planning, ctx.get("tech_spec"))
    model = _Model()

    # T01 계획 -> T02 코드 작성
    plan = _own_test_files(build_test_plan(criteria, tech_spec, generate_json=model, feature_behaviors=behaviors))
    _save(run_id, "test_plan.json", plan)
    drafts = generate_test_drafts(plan, criteria, tech_spec, _repo_context(root, sha, ctx.get("tech_spec")), model, feature_behaviors=behaviors)

    # T03 커밋 -> T04 실행·집계 (pytest는 이 서버에서 직접 실행)
    test_sha = _commit_tests(_Workspace(run_id, root), root, sha, criteria, plan, drafts, model)

    if gitops.git(root, "rev-parse", "HEAD") != test_sha:
        raise Exception(f"작업 공간이 테스트 커밋({test_sha[:12]})에 있지 않습니다.")

    execution, report_xml = _run_tests(root, pid, test_sha)
    try:
        results = summarize_test_results(criteria, plan, report_xml)
    except ET.ParseError as e:
        execution.update(status="execution_error", message=f"JUnit XML을 읽지 못했습니다. {e}")
        report_xml = None
        results = summarize_test_results(criteria, plan, None)
    analysis = analyze_test_failures(criteria, plan, results, execution, report_xml, model)
    execution["report_xml"] = report_xml
    
    report = {"test_commit_sha": test_sha, "execution": execution, "results_by_ac": results, "failure_analysis": analysis}
    evidence = str(_save(run_id, f"result_{test_sha[:12]}.json", report))

    # 실패 원인: 실패 분석에서 조건별 첫 오류 메시지
    reasons = {}
    for t in (analysis or {}).get("failed_tests", []):
        err = (t.get("errors") or [{}])[0]
        reasons.setdefault(t["ac_id"], (err.get("message") or err.get("details") or "")[:500])

    out_results = [
        {"ac_id": ac_id, "result": status, "evidence_path": evidence, "reason": reasons.get(ac_id)}
        for ac_id, status in results.items()
    ]
    # 출시 범위 밖 기능의 완료 조건은 검사하지 않는다
    out_results += [
        {"ac_id": c["id"], "result": "not_run", "evidence_path": None, "reason": "출시 범위 밖 기능"}
        for c in ctx["criteria"] if c.get("feature_id") not in included
    ]

    counts = {s: sum(1 for r in results.values() if r == s) for s in ("pass", "fail", "not_run")}
    summary = f"배포 전 검사: 통과 {counts['pass']}, 실패 {counts['fail']}, 미실행 {counts['not_run']} (테스트 커밋 {test_sha[:12]})"
    if execution.get("status") != "exited":
        summary += f" - 실행 오류: {execution.get('message') or execution.get('status')}"
    return {"sha": test_sha, "results": out_results, "summary": summary, "usage": model.usage}
