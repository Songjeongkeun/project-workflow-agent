"""
QA 실행 및 최종 PDF 생성

실행:
python main.py <실행 URL> --program-name <프로그램명> --source <소스 폴더> --context <기획·설계 자료> ...
"""
import argparse
import json
import re
from datetime import datetime
from uuid import uuid4
from pathlib import Path
from urllib.parse import urlsplit

from exploratory_tester import run_exploratory_test, load_checklist as load_first_checklist
from exploratory_tester import validate_results as validate_first_results
from requirement_tester import load_project_context, run_requirement_test, load_checklist as load_second_checklist
from requirement_tester import validate_results as validate_second_results
from schemas import TestResults, VerifiedTestResults, TestResult
from report_generator import generate_report

BASE_DIR = Path(__file__).resolve().parent


def save_results(path: Path, results: TestResults) -> None:
    """완료된 검사 결과를 원자적으로 저장"""
    temp = path.with_suffix(".tmp")
    temp.write_text(results.model_dump_json(indent=2), encoding="utf-8")
    temp.replace(path)


def run_qa(
    program_name: str,
    url: str,
    source_path: str | Path,
    context_paths: list[str | Path],
    timeout: int = 1800,
    output_dir: str | Path = BASE_DIR / "outputs",
    resume_dir: str | Path | None = None
) -> Path:
    """전달받은 실행 URL로 1차·2차 테스트를 수행하고 PDF 경로를 반환"""
    program_name = program_name.strip()
    url = url.strip()
    if not program_name:
        raise ValueError("프로그램명이 필요합니다.")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("http:// 또는 https:// 형식의 실행 URL이 필요합니다.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL에 계정 정보를 포함하지 마세요.")
    # 잘못된 포트는 실행 전에 확인한다.
    _ = parsed.port
    if timeout <= 0:
        raise ValueError("timeout은 양수여야 합니다.")

    # 1차 실행 전에 2차 입력 자료가 있는지 확인
    # 확인한 자료는 1차 Codex 호출에 전달하지 않는다.
    source = Path(source_path).resolve(strict=True)
    if not source.is_dir():
        raise ValueError("소스 코드 경로는 폴더여야 합니다.")
    contexts = [Path(path).resolve(strict=True) for path in context_paths]
    load_project_context(contexts)
    output = Path(output_dir).resolve()

    # 실행마다 별도 폴더를 사용해 이전 결과가 섞이는 것을 방지
    metadata = {
        "program_name": program_name,
        "url": url,
        "source": str(source),
        "contexts": [str(path) for path in contexts],
    }
    if resume_dir is not None:
        run_dir = Path(resume_dir).resolve(strict=True)
        saved_metadata = json.loads((run_dir / "run_info.json").read_text(encoding="utf-8"))
        if saved_metadata != metadata:
            raise ValueError("재개할 검사와 현재 입력 정보가 다릅니다.")
    else:
        safe_name = re.sub(r"[^\w.-]", "_", program_name).strip(". ") or "program"
        run_dir = output / "runs" / f"{safe_name}_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:8]}"
        run_dir.mkdir(parents=True, exist_ok=False)
        (run_dir / "run_info.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    first_path = run_dir / "exploratory_result.json"
    second_path = run_dir / "requirement_result.json"
    if second_path.exists() and not first_path.exists():
        raise ValueError("2차 결과에 대응하는 1차 결과가 없습니다. 새 검사를 실행하세요.")

    print(f"[QA 시작] {program_name}")
    print(f"[중간 결과 저장 경로] {run_dir}")
    print("[1/3] 1차 탐색 테스트")
    if first_path.exists():
        saved = json.loads(first_path.read_text(encoding="utf-8"))
        if "evidence_log" in saved:
            first_results = VerifiedTestResults.model_validate(saved)
            plain = TestResults(results=[TestResult.model_validate(
                item.model_dump(exclude={"evidence_ids"})) for item in first_results.results])
            validate_first_results(plain.model_dump(), load_first_checklist())
        else:
            first_results = validate_first_results(saved, load_first_checklist())
        print("[1차 완료 결과 재사용]")
    else:
        first_results = run_exploratory_test(url=url, timeout=timeout)
        save_results(first_path, first_results)

    print("[2/3] 2차 심화 테스트")
    if second_path.exists():
        saved = json.loads(second_path.read_text(encoding="utf-8"))
        if "evidence_log" in saved:
            second_results = VerifiedTestResults.model_validate(saved)
            plain = TestResults(results=[TestResult.model_validate(
                item.model_dump(exclude={"evidence_ids"})) for item in second_results.results])
            validate_second_results(plain.model_dump(), load_second_checklist())
        else:
            second_results = validate_second_results(saved, load_second_checklist())
        print("[2차 완료 결과 재사용]")
    else:
        second_results = run_requirement_test(
            url=url, source_path=source, context_paths=contexts,
            first_results=first_results, timeout=timeout
        )
        save_results(second_path, second_results)

    print("[3/3] PDF 보고서 생성")
    pdf_path = generate_report(
        program_name=program_name,
        exploratory_results=first_results.model_dump(mode="json")["results"],
        requirement_results=second_results.model_dump(mode="json")["results"],
        output_dir=output
    )
    print(f"[QA 완료] {pdf_path}")
    return pdf_path


def main() -> int:
    parser = argparse.ArgumentParser(description="A04 1차·2차 탐색 QA 및 PDF 보고서 생성")
    parser.add_argument("url", help="이미 실행 중인 테스트 대상 URL")
    parser.add_argument("--program-name", required=True, help="프로그램명")
    parser.add_argument("--source", required=True, help="테스트 대상 소스 코드 폴더")
    parser.add_argument("--context", nargs="+", required=True,
                        help="기획·설계 자료 파일 또는 폴더(JSON/TXT/MD)")
    parser.add_argument("--timeout", type=int, default=1800, help="각 테스트 제한 시간(초)")
    parser.add_argument("--output-dir", type=Path, default=BASE_DIR / "outputs",
                        help="PDF 저장 폴더")
    parser.add_argument("--resume-dir", type=Path, help="같은 버전과 테스트 환경의 이전 실행 폴더")
    args = parser.parse_args()

    try:
        run_qa(
            program_name=args.program_name,
            url=args.url,
            source_path=args.source,
            context_paths=args.context,
            timeout=args.timeout,
            output_dir=args.output_dir,
            resume_dir=args.resume_dir
        )
        return 0
    except (OSError, ValueError, RuntimeError, TimeoutError) as exc:
        print(f"[QA 실패] {exc}")
        return 1
    except KeyboardInterrupt:
        print("\n[QA 중단] 사용자 요청으로 검사를 종료합니다.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
