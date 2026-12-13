"""생성된 코드를 격리해서 실행한다 (backend 11번).

npm install, make test는 명령 이름만 정해져 있고, 실제로 무엇을 할지는
에이전트가 쓴 파일(package.json의 postinstall, Makefile의 test:)이 정한다.
그래서 서버에서 바로 돌리지 않고, 명령마다 새 컨테이너를 띄워 그 안에서 실행한 뒤 지운다.

컨테이너 안에서 보이는 것: 이 프로젝트의 작업 공간(/workspace)뿐. 그중 .git은 읽기만 된다
보이지 않는 것: .env(토큰), orbit.db, 다른 프로젝트, docker 소켓
"""

import json
import subprocess
import uuid
from pathlib import Path, PurePosixPath

import config
from workspace_server.guards import Denied

# 패키지를 받아야 하는 명령만 네트워크를 연다. 빌드·테스트는 네트워크 없이 (밖으로 보내기 방지)
NEEDS_NETWORK = (
    ["npm", "install"],
    ["npm", "install", "--prefix", "frontend"],  # A04 화면 테스트 전 프런트 빌드 (a04_tester.FRONTEND_DIRS)
    ["pip", "install", "-r", "requirements.txt"],
)


def docker_args(root: Path, project_id: int, args: list[str], name: str) -> list[str]:
    """`docker run` 인자 목록을 만든다. 테스트에서 이 함수만 따로 확인한다."""
    network = "bridge" if args in NEEDS_NETWORK else "none"
    # .git은 읽기 전용으로 덮어 붙인다. 컨테이너 안 코드가 훅이나 git 설정을 심어 두면
    # 나중에 서버가 git commit·push를 할 때 서버에서 (토큰과 함께) 실행되기 때문
    git_dir = ["-v", f"{root / '.git'}:/workspace/.git:ro"] if (root / ".git").is_dir() else []
    return [
        "docker", "run", "--rm", "--name", name,
        "--label", f"orbit.project={project_id}",
        "--network", network,
        # root가 아닌 사용자로 실행. 만든 파일의 소유자도 서버 사용자와 같아서 git이 그대로 다룰 수 있다
        "--user", config.SANDBOX_USER,
        # 권한 상승 막기: 리눅스 권한을 모두 버리고, setuid 프로그램으로 권한을 얻지 못하게 한다
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        # 자원 한도: 무한 루프나 fork 폭탄이 서버 전체를 멈추지 못하게
        "--memory", config.SANDBOX_MEMORY, "--cpus", config.SANDBOX_CPUS, "--pids-limit", "512",
        # 환경 변수는 아래 것만 준다 (서버의 토큰은 넘어가지 않는다)
        "--env", "HOME=/tmp",
        # pip 설치 위치를 작업 공간 안으로: 컨테이너가 지워져도 다음 명령(make test)에서 쓸 수 있게
        "--env", "PIP_USER=1",
        "--env", "PYTHONUSERBASE=/workspace/.orbit/python",
        "--env", "PATH=/workspace/.orbit/python/bin:/usr/local/bin:/usr/bin:/bin",
        "--tmpfs", "/tmp:rw,size=512m",
        # 이 프로젝트 폴더만 붙인다
        "-v", f"{root}:/workspace", *git_dir, "-w", "/workspace",
        config.SANDBOX_IMAGE, *args,
    ]


def run(root: Path, project_id: int, args: list[str]) -> dict:
    """컨테이너에서 명령을 실행하고 run_command와 같은 모양의 결과를 돌려준다."""
    name = f"orbit-cmd-p{project_id}-{uuid.uuid4().hex[:8]}"
    try:
        r = subprocess.run(
            docker_args(root, project_id, args, name),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=config.COMMAND_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        # subprocess만 끊으면 컨테이너는 계속 돈다. 이름으로 찾아서 멈춘다 (--rm이라 멈추면 지워짐)
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=30)
        return {"exit_code": None, "timed_out": True, "stdout": "",
                "stderr": f"{config.COMMAND_TIMEOUT}초를 넘겨 멈췄습니다."}

    return {"exit_code": r.returncode, "timed_out": False,
            "stdout": r.stdout[-config.OUTPUT_LIMIT:], "stderr": r.stderr[-config.OUTPUT_LIMIT:]}


# ---- 배포 전 docker-compose.yml 검사 ----

# 이 중 하나라도 있으면 컨테이너가 서버 자체를 다룰 수 있다
BAD_SERVICE_KEYS = ("privileged", "network_mode", "pid", "ipc", "userns_mode", "uts", "cgroup",
                    "cap_add", "devices", "device_cgroup_rules", "security_opt", "cgroup_parent")


def compose_problems(cfg: dict, folder: Path, port: int) -> list[str]:
    """`docker compose config`로 해석한 설정에서 허용하지 않는 항목을 찾는다. 테스트는 이 함수만 본다."""
    folder = folder.resolve()

    def inside(p) -> bool:
        return Path(p).resolve().is_relative_to(folder)

    def is_path(p) -> bool:  # 서버(리눅스)의 /로 시작하는 경로. 이 PC(Windows)의 C:\ 경로도 포함
        return PurePosixPath(str(p)).is_absolute() or Path(str(p)).is_absolute()

    problems = []
    for name, svc in (cfg.get("services") or {}).items():
        problems += [f"{name}.{key}" for key in BAD_SERVICE_KEYS if svc.get(key)]

        # 서버의 폴더를 붙이는 것은 저장소 폴더 안만 허용 (예: - /:/host, - ~/orbit/.env:/x 는 거부)
        for v in svc.get("volumes") or []:
            # 변수를 풀지 않은 설정(--no-interpolate)에서는 변수가 든 짧은 형식이 글자 그대로 온다.
            # 그 설정은 env_file만 보므로 건너뛴다 (변수를 푼 설정에서는 항상 사전이라 여기서 검사된다)
            if not isinstance(v, dict):
                continue
            if v.get("type") == "bind" and not inside(v.get("source", "/")):
                problems.append(f"{name}.volumes {v.get('source')}")

        # 이미지 빌드 재료도 저장소 안만. 밖을 가리키면 .env가 이미지에 들어갈 수 있다
        build = svc.get("build") or {}
        if build and not inside(build.get("context", "/")):
            problems.append(f"{name}.build.context {build.get('context')}")
        dockerfile = build.get("dockerfile") or ""
        if is_path(dockerfile) and not inside(dockerfile):
            problems.append(f"{name}.build.dockerfile {dockerfile}")
        # 추가 빌드 재료 중 서버 폴더를 가리키는 것 (service:이름, 이미지·URL은 서버 파일이 아니라 괜찮다)
        for ctx_name, src in (build.get("additional_contexts") or {}).items():
            if is_path(src) and not inside(src):
                problems.append(f"{name}.build.additional_contexts.{ctx_name} {src}")

        # 서버 파일을 환경 변수로 읽어 들이는 것 (예: env_file: /home/.../orbit/.env)
        for f in svc.get("env_file") or []:
            path = f.get("path", "") if isinstance(f, dict) else str(f)
            if "$" in path or not inside(path):
                problems.append(f"{name}.env_file {path}")

        # 다른 컨테이너(이 프로젝트 밖)의 볼륨을 빌려 쓰는 것
        for v in svc.get("volumes_from") or []:
            if str(v).startswith("container:"):
                problems.append(f"{name}.volumes_from {v}")

        # 바깥 포트는 이 프로젝트에 정해 준 포트(9000+pid)만
        for p in svc.get("ports") or []:
            if not isinstance(p, dict):  # 예: "${ORBIT_PORT}:8000" (변수를 풀지 않은 설정. 위 volumes와 같은 이유)
                continue
            if str(p.get("published") or "") not in ("", str(port)):
                problems.append(f"{name}.ports {p.get('published')}")

    # 이름 있는 볼륨으로 서버 폴더를 붙이는 우회 (driver_opts: {o: bind, device: /})
    for vname, vol in (cfg.get("volumes") or {}).items():
        if (vol or {}).get("driver_opts"):
            problems.append(f"volumes.{vname}.driver_opts")

    # secrets·configs의 file: 로 서버 파일을 컨테이너에 넣는 것
    for kind in ("secrets", "configs"):
        for sname, item in (cfg.get(kind) or {}).items():
            path = (item or {}).get("file")
            if path and not inside(path):
                problems.append(f"{kind}.{sname}.file {path}")

    return problems


def raw_compose_problems(text: str) -> list[str]:
    """docker compose config 결과에는 남지 않아 따로 원본에서 보는 항목.

    include는 해석되면서 사라지는데, include의 env_file은 서버 파일(.env 등)의 값을
    ${변수}로 설정 안에 끼워 넣을 수 있다. 그래서 include 자체를 쓰지 못하게 한다.
    """
    import yaml  # langchain-core가 함께 설치하는 PyYAML

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return []  # 문법 오류는 docker compose config가 알려 준다
    return ["include"] if isinstance(data, dict) and "include" in data else []


# compose 명령은 항상 이 파일만 읽게 한다. 지정하지 않으면 compose.yaml이 먼저 읽히고
# docker-compose.override.yml이 자동으로 합쳐져서, 검사한 파일과 실제로 띄우는 설정이 달라진다
COMPOSE_FILE = ["-f", "docker-compose.yml"]


def check_compose(folder: Path, project: str, env: dict, port: int) -> None:
    """docker compose가 해석한 최종 설정으로 검사한다 (YAML을 직접 읽으면 extends, ${변수} 등을 놓친다)."""
    base = ["docker", "compose", *COMPOSE_FILE, "-p", project, "config", "--format", "json"]

    def config(*extra: str) -> dict:
        r = subprocess.run(
            [*base, *extra],
            cwd=folder, env={"PATH": "/usr/local/bin:/usr/bin:/bin", **env},
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if r.returncode != 0:
            raise Denied(f"docker-compose.yml을 읽을 수 없습니다: {(r.stderr or r.stdout)[-500:]}")
        return json.loads(r.stdout)

    problems = raw_compose_problems((folder / "docker-compose.yml").read_text(encoding="utf-8", errors="replace"))
    problems += compose_problems(config(), folder, port)
    # env_file은 보통 내용이 environment로 풀려서 경로가 사라진다. 풀지 않은 설정에서 경로만 따로 본다
    raw = config("--no-interpolate", "--no-env-resolution")
    problems += [p for p in compose_problems(raw, folder, port) if ".env_file " in p]
    if problems:
        raise Denied("docker-compose.yml에 허용하지 않는 설정이 있습니다: " + ", ".join(problems))
