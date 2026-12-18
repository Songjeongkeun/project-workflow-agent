"""Notion에 게시할 문서 내용 (02 4.6).

문서는 이 파일의 함수가 정해진 형식의 마크다운으로 만든다. LLM이 직접 쓰지 않는다.
Notion은 팀이 확인하는 곳이다. 버전·승인·변경 이력의 기준은 서버 DB이고,
Notion에서 내용을 고쳐도 Orbit에는 반영하지 않는다 (내용 변경은 변경 요청으로).
"""

TITLES = {
    "planning": "기획서와 완료 조건",
    "tech_spec": "기술 명세",
    "checks": "검사 결과",
    "deploy": "배포 기록",
    "releases": "배포 이력",
}
RELEASES_INTRO = "배포할 때마다 그때의 기획서·API 명세서·QA 보고서를 하위 페이지로 남깁니다. 위 '배포 기록'은 마지막 배포만 보여 줍니다."

# 페이지 아이콘 (project = 프로젝트 상위 페이지)
ICONS = {"project": "📁", "planning": "📋", "tech_spec": "🧩", "checks": "✅", "deploy": "🚢", "releases": "🗂️"}

NOTICE = "Orbit이 자동으로 게시하는 문서입니다. 여기서 고친 내용은 Orbit에 반영되지 않습니다. 내용을 바꾸려면 Orbit에서 변경 요청을 하세요."


def _head(status: str, link: str, color: str = "blue_bg") -> str:
    """맨 위 상태 상자와 안내 문구 (Notion 마크다운의 callout 블록).

    color: 초안 yellow_bg, 확정·모두 통과 green_bg, 실패가 있으면 red_bg
    """
    return (
        f'<callout icon="📌" color="{color}">\n\t**{status}** · [Orbit에서 보기]({link})\n</callout>\n'
        f'<callout icon="ℹ️" color="gray_bg">\n\t{NOTICE}\n</callout>\n\n'
    )


def _color(results: list[dict]) -> str:
    return "green_bg" if results and all(r["result"] == "pass" for r in results) else "red_bg"


def _one_line(text) -> str:
    return str(text or "").replace("\n", " ").strip()


def planning(version: dict, bundle: dict, link: str) -> str:
    """완료 조건 목록. 기획서 본문은 PDF로 붙인다 (notify._publish_notion)."""
    confirmed = version["status"] == "confirmed"
    status = "확정" if confirmed else "초안"
    lines = [_head(f"{status} v{version['version']}", link, "green_bg" if confirmed else "yellow_bg"), "## 완료 조건", ""]
    for c in bundle["criteria"]:
        need = "필수" if c.get("required") else "선택"
        lines.append(f"- **{c['id']}** ({c.get('feature_id', '')}, {need}) {_one_line(c.get('condition'))}")
    return "\n".join(lines) + "\n"


def _ids(item: dict) -> str:
    """이어진 기능·완료 조건 ID. 없으면 빈 문자열."""
    ids = [*(item.get("feature_ids") or []), *(item.get("linked_ac_ids") or [])]
    return f" ({', '.join(ids)})" if ids else ""


def _section(title: str, rows: list[str]) -> list[str]:
    return [f"## {title}", "", *(rows or ["- (없음)"]), ""]


def tech_spec(version: dict, spec: dict, sha: str, link: str) -> str:
    """A03 기술 명세 (확인용). 필드 이름은 code_agent/spec_schema.py의 TechSpec을 따른다."""
    components = [f"- **{_one_line(c.get('name'))}** {_one_line(c.get('role'))}{_ids(c)}" for c in spec.get("components") or []]
    apis = []
    for a in spec.get("apis") or []:
        apis.append(f"- `{a.get('method', '')} {a.get('path', '')}` {_one_line(a.get('purpose'))}{_ids(a)}")
        if a.get("request"):
            apis.append(f"\t- 요청: {_one_line(a['request'])}")
        if a.get("response"):
            apis.append(f"\t- 응답: {_one_line(a['response'])}")
        for e in a.get("errors") or []:
            apis.append(f"\t- 오류 {e.get('status', '')}: {_one_line(e.get('condition'))} → {_one_line(e.get('message'))}")
    entities = []
    for e in spec.get("data_entities") or []:
        fields = ", ".join(f"{f.get('name')}({f.get('data_type')}{', 필수' if f.get('is_required') else ''})" for f in e.get("fields") or [])
        entities.append(f"- **{_one_line(e.get('name'))}** {fields}{_ids(e)}")
    lines = [_head(f"v{version['version']} · 후보 버전 {sha[:12]}", link)]
    lines += _section("구성 요소", components) + _section("API", apis) + _section("데이터", entities)
    lines += _section("바꿀 파일 범위", [f"- `{p}`" for p in spec.get("planned_paths") or []])
    revisions = spec.get("revisions") or []
    if revisions:  # 반려 뒤 수정은 명세를 다시 만들지 않으므로 무엇을 고쳤는지 따로 보인다
        rows = ["아래 수정은 위 명세를 다시 만들지 않고 코드에 바로 반영했습니다. API가 바뀌었을 수 있으니 바뀐 파일을 함께 확인하세요.", ""]
        for i, r in enumerate(revisions, 1):
            rows.append(f"- **수정 {i}** ({r.get('at', '')}) {_one_line(r.get('summary'))}")
            rows += [f"\t- 요청: {_one_line(x)}" for x in r.get("requests") or []]
            if r.get("changed_files"):
                rows.append("\t- 바뀐 파일: " + ", ".join(f"`{p}`" for p in r["changed_files"]))
        lines += _section("반려 뒤 수정 내역", rows)
    return "\n".join(lines).rstrip() + "\n"


def _results(results: list[dict], criteria: dict[str, dict]) -> list[str]:
    mark = {"pass": "통과", "fail": "실패"}
    lines = []
    for r in results:
        c = criteria.get(r["ac_id"], {})
        lines.append(f"- **{r['ac_id']}** {mark.get(r['result'], r['result'])} · {_one_line(c.get('condition'))}")
    return lines or ["- (검사 결과 없음)"]


def checks(sha: str, results: list[dict], criteria: dict[str, dict], link: str) -> str:
    """A04 배포 전 검사 결과 (G4 승인 대상)."""
    passed = sum(1 for r in results if r["result"] == "pass")
    lines = [_head(f"배포 전 검사 {passed}/{len(results)} 통과 · 버전 {sha[:12]}", link, _color(results)),"## 완료 조건별 결과", ""]
    return "\n".join(lines + _results(results, criteria)) + "\n"


def deploy(run: dict, check: str, link: str) -> str:
    """A05 배포 결과와 배포 확인 (완료 조건 검사 결과는 배포 전 검사 문서에 있다)."""
    lines = [
        _head("배포 완료", link, "green_bg"),
        "## 배포",
        "",
        f"- 주소: {run['deployment_url']}",
        f"- 커밋: `{(run['pushed_sha'] or '')[:12]}`",
        f"- 배포 ID: {run['deployment_id']}",
        f"- 배포 확인: {check}",
    ]
    return "\n".join(lines) + "\n"


def release(rel: dict, link: str, github: str | None) -> str:
    """배포 이력의 배포 한 건. PDF는 페이지 아래에 붙는다."""
    from services.releases import body

    lines = [_head(f"배포 v{rel['number']}", link, "green_bg"), "## 이번 배포의 문서", "", body(rel)]
    if github:
        lines.append(f"- GitHub 릴리스: {github}")
    lines += ["", "기획서·API 명세서 번호는 바뀐 때만 올라갑니다. 지난 배포와 같으면 그 문서는 바뀌지 않은 것입니다."]
    return "\n".join(lines) + "\n"
