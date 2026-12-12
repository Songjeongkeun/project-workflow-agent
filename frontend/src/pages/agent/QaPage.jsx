import { useState } from "react";
import { useOutletContext } from "react-router-dom";
import { getBlob } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import { AgentLayout, ArtHead, Decide, Before, Nothing, Sheet, useAction } from "../../components/agent/Agent";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Icon from "../../components/icon/Icon";
import Loading from "../../components/loading/Loading";
import Tabs from "../../components/tabs/Tabs";
import { shortSha } from "../../utils/labels";
import styles from "./AgentPages.module.css";

const SECURITY = { pass: "취약한 의존성 없음", fail: "취약한 의존성 있음", error: "검사 중 오류", not_run: "하지 않음" };
const STATUS = [
  ["PASS", "통과"],
  ["FAIL", "실패"],
  ["NOT_APPLICABLE", "해당 없음"],
  ["NOT_TESTED", "못 함"],
];

// A06 QA: 테스트를 통과한 커밋을 따로 띄워 실제 화면을 눌러 보고, 찾은 결함은 GitHub 이슈로 남긴다.
// 결함이 있어도 실행은 G4(배포 승인)로 넘어가고, 배포 담당이 이 결과를 보고 정한다.
export default function QaPage() {
  const { project, reloadProject, run, reloadRun } = useOutletContext();
  const [, error, data, reload] = useApi(`/projects/${project.id}/agents/A06`, POLL_MS);
  const refresh = () => Promise.all([reload(), reloadProject(), reloadRun()]);
  const [busy, actionError, act] = useAction(refresh);
  const [phase, setPhase] = useState(null); // 고른 단계 탭 (null이면 첫 단계)
  const [status, setStatus] = useState(null); // 고른 판정 탭 (null이면 실패가 있을 때 실패, 없으면 통과)

  if (!data) return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const qa = data.qa;
  const working = run.status === "running" && run.current_step === "A06";
  const failed = run.ask?.kind === "failed" && run.ask.agent === "A06";
  // 보고서는 로그인 정보를 실어 받아야 해서 링크 대신 파일로 내려받는다 (주소는 /api로 시작한다)
  const openReport = (url) =>
    act(async () => {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(await getBlob(url.replace(/^\/api/, "")));
      a.download = `${project.name} QA 보고서.pdf`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    });
  const facts = qa
    ? [
        ["결과", qa.summary],
        ["검사한 커밋", shortSha(qa.sha)],
        ["보안 검사", SECURITY[qa.security_status] ?? qa.security_status],
        ["멈춘 이유", failed && run.failure?.reason],
      ]
    : [["멈춘 이유", failed && run.failure?.reason]];

  const side = (
    <>
      <h2 className={styles.deployTitle}>{working ? "실제 화면을 눌러 보고 있습니다" : qa ? "QA를 마쳤습니다" : "QA 전입니다"}</h2>
      <dl className={styles.facts}>
        {facts
          .filter(([, v]) => v)
          .map(([k, v]) => (
            <div key={k}>
              <dt>{k}</dt>
              <dd>{v}</dd>
            </div>
          ))}
      </dl>
      <ErrorBox error={actionError} />
      {qa?.report_url && (
        <Button block variant="secondary" className={styles.open} disabled={busy} onClick={() => openReport(qa.report_url)}>
          QA 보고서 받기 (PDF)
        </Button>
      )}
      <Decide agent="A06" project={project} run={run} reload={refresh}>
        <Button block className={styles.main} to={`/projects/${project.id}/agents/A05`}>
          배포 승인 화면 열기
        </Button>
      </Decide>
    </>
  );

  if (!qa) {
    return (
      <AgentLayout side={side} title="QA">
        <Before
          agent="A06"
          project={project}
          run={run}
          working={working}
          title={working ? "실제 화면을 눌러 보고 있어요" : "QA에서 찾은 결함을 여기서 봅니다"}
          text={working ? "테스트를 통과한 버전을 따로 띄워 화면을 직접 눌러 보고, 의존성에 알려진 취약점이 있는지 확인합니다. 길면 30분쯤 걸립니다." : undefined}
        />
      </AgentLayout>
    );
  }

  // 모든 판정. 예전 결과(checks 없음)는 실패만 있다. 보안 결함은 checks에 없어 결함 목록에서 가져온다
  const checks = [
    ...(qa.checks ?? []),
    ...qa.defects.filter((d) => !qa.checks || d.phase === "보안").map((d) => ({ ...d, status: "FAIL" })),
  ];
  const issueOf = (c) => qa.defects.find((d) => d.phase === c.phase && d.id === c.id && d.name === c.name)?.issue_url;
  const phases = [...new Set([...Object.keys(qa.counts), ...checks.map((c) => c.phase)])];
  const nowPhase = phases.includes(phase) ? phase : phases[0];
  const inPhase = checks.filter((c) => c.phase === nowPhase);
  const statusTabs = STATUS.map(([value, label]) => ({ value, label, count: inPhase.filter((c) => c.status === value).length }));
  const nowStatus = status ?? (inPhase.some((c) => c.status === "FAIL") ? "FAIL" : "PASS");
  const shown = inPhase.filter((c) => c.status === nowStatus);
  const nowLabel = STATUS.find(([k]) => k === nowStatus)[1];

  return (
    <AgentLayout side={side} title="QA">
      <ArtHead title="QA 결과" sub={qa.defect_count ? `결함 ${qa.defect_count}건` : "결함 없음"} />
      <Sheet>
        {phases.length > 0 && (
          <div className={styles.qaTabs}>
            <Tabs
              items={phases.map((p) => ({ value: p, label: p, count: checks.filter((c) => c.phase === p).length }))}
              value={nowPhase}
              onChange={(p) => {
                setPhase(p);
                setStatus(null);
              }}
            />
            <Tabs items={statusTabs} value={nowStatus} onChange={setStatus} />
          </div>
        )}
        {!qa.checks && <p className={styles.oldNote}>예전 QA 결과라 실패 항목만 볼 수 있습니다.</p>}
        {phases.length === 0 && <Nothing>찾은 결함이 없습니다.</Nothing>}
        {phases.length > 0 && shown.length === 0 && <p className={styles.oldNote}>{nowPhase}에서 {nowLabel} 판정을 받은 항목이 없습니다.</p>}
        {shown.map((c) => {
          const issue = issueOf(c);
          return (
            <section key={`${c.phase}-${c.id}-${c.name}`} className={`${styles.check} ${styles[`check_${c.status}`] ?? ""}`}>
              <h3>
                {c.status === "FAIL" && <Icon name="fail" size={17} />}
                {c.name}
              </h3>
              <dl>
                {[
                  ["입력과 행동", c.input_action],
                  ["기대 결과", c.expected_result],
                  ["실제 결과", c.actual_result],
                  ["비고", c.note],
                ]
                  .filter(([, v]) => v)
                  .map(([k, v]) => (
                    <div key={k}>
                      <dt>{k}</dt>
                      <dd>{v}</dd>
                    </div>
                  ))}
              </dl>
              <small>
                {c.id}
                {c.status === "FAIL" &&
                  (issue ? (
                    <>
                      {" · "}
                      <a href={issue} target="_blank" rel="noreferrer">
                        GitHub 이슈 #{issue.split("/").pop()}
                      </a>
                    </>
                  ) : (
                    " · 이슈를 남기지 못함"
                  ))}
              </small>
            </section>
          );
        })}
      </Sheet>
    </AgentLayout>
  );
}
