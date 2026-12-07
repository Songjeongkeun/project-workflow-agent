"""
보안 테스트 통합 실행 및 PDF 보고서 생성
"""
import argparse

from pathlib import Path
from qa_workspace import prepare_repository, validate_repository_url
from qa_security import run_sca_test
from static_tester import run_static_test
from dynamic_tester import run_dynamic_test, validate_target_url
from schemas import SecurityTestResults, TestResults, load_checklist, validate_results
from qa_contract import get_security_status
from report_generator import generate_report

BASE_DIR = Path(__file__).resolve().parent


def incomplete_results(checklist_name: str, reason: str) -> TestResults:
    """검사 실행 실패 시 NOT_TESTED 결과 생성"""
    checklist = load_checklist(BASE_DIR / 'checklists' / checklist_name)
    results = validate_results({'results': []}, checklist)

    for result in results.results:
        result.actual_result = '검사 실행 실패'
        result.note = reason

    return results


def run_security_qa(
    program_name: str,
    repo_url: str,
    target_url: str,
    tested_sha: str,
    git_timeout: int = 120,
    scan_timeout: int = 300,
    agent_timeout: int = 1800,
    output_dir: str | Path = BASE_DIR / 'outputs'
) -> Path:
    """전체 보안 검사 실행 및 PDF 경로 반환"""
    program_name = program_name.strip()
    repo_url = validate_repository_url(repo_url)
    target_url = validate_target_url(target_url)

    if not program_name:
        raise ValueError('프로그램명이 필요합니다.')
    if min(git_timeout, scan_timeout, agent_timeout) <= 0:
        raise ValueError('제한 시간은 양수여야 합니다.')

    print(f'[보안 QA 시작] {program_name}')
    print(f'[GitHub 저장소] {repo_url}')
    print(f'[실행 URL] {target_url}')

    # GitHub 저장소 다운로드
    with prepare_repository(repo_url, tested_sha, git_timeout) as workspace:

        # 1. 의존성 검사
        print('\n[1/4] SCA 의존성 검사')
        try:
            sca_results = run_sca_test(workspace, timeout=scan_timeout)
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            reason = f'SCA 검사 실행 오류: {type(error).__name__}'
            print(reason)
            sca_results = incomplete_results('sca_checklist.json', reason)

        # 2. 정적 보안 검사
        print('\n[2/4] SAST 정적 보안 검사')
        try:
            static_results = run_static_test(
                workspace, scan_timeout=scan_timeout, agent_timeout=agent_timeout
            )
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            reason = f'SAST 검사 실행 오류: {type(error).__name__}'
            print(reason)
            static_results = incomplete_results('static_checklist.json', reason)

        # 3. 동적 보안 검사
        print('\n[3/4] 동적 보안 검사')
        try:
            dynamic_results = run_dynamic_test(
                url=target_url, workspace=workspace,
                static_results=static_results, timeout=agent_timeout
            )
        except (OSError, RuntimeError, ValueError, TimeoutError) as error:
            reason = f'동적 보안 검사 실행 오류: {type(error).__name__}'
            print(reason)
            dynamic_results = incomplete_results('dynamic_checklist.json', reason)

    # 4. 검사 결과 통합
    results = SecurityTestResults(
        sca_results=sca_results,
        static_results=static_results,
        dynamic_results=dynamic_results
    )

    security_status = get_security_status(results)
    print(f'\n[내부 보안 검사 상태] {security_status}')

    # 5. PDF 보고서 생성
    print('[4/4] PDF 보고서 생성')
    pdf_path = generate_report(
        program_name=program_name,
        sca_results=results.sca_results.model_dump(mode='json')['results'],
        static_results=results.static_results.model_dump(mode='json')['results'],
        dynamic_results=results.dynamic_results.model_dump(mode='json')['results'],
        output_dir=output_dir
    )

    print(f'[보안 QA 완료] {pdf_path}')
    return pdf_path


def main() -> int:
    parser = argparse.ArgumentParser(description='보안 테스트 및 PDF 보고서 생성')

    parser.add_argument('url', help='프로그램 실행 URL')
    parser.add_argument('--program-name', required=True, help='프로그램명')
    parser.add_argument('--repo-url', required=True, help='GitHub 저장소 주소')
    parser.add_argument('--tested-sha', required=True, help='A04 검증 대상 커밋 SHA')
    parser.add_argument('--git-timeout', type=int, default=120)
    parser.add_argument('--scan-timeout', type=int, default=300)
    parser.add_argument('--agent-timeout', type=int, default=1800)
    parser.add_argument('--output-dir', type=Path, default=BASE_DIR / 'outputs')

    args = parser.parse_args()

    try:
        run_security_qa(
            program_name=args.program_name,
            repo_url=args.repo_url,
            target_url=args.url,
            tested_sha=args.tested_sha,
            git_timeout=args.git_timeout,
            scan_timeout=args.scan_timeout,
            agent_timeout=args.agent_timeout,
            output_dir=args.output_dir
        )
        return 0

    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        print(f'[보안 QA 실패] {error}')
        return 1

    except KeyboardInterrupt:
        print('\n[보안 QA 중단] 사용자 요청으로 종료합니다.')
        return 130


if __name__ == '__main__':
    raise SystemExit(main())