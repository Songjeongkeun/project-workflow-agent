import { useOutletContext } from "react-router-dom";
import { getBlob } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import { AgentLayout, ArtHead, Decide, Before, Nothing, Sheet, useAction } from "../../components/agent/Agent";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Icon from "../../components/icon/Icon";
import Loading from "../../components/loading/Loading";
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
  const { project, run } = useOutletContext();
  const [, error, data] = useApi(`/projects/${project.id}/agents/A06`, POLL_MS);
  const [busy, actionError, act] = useAction(() => {});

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
      <Decide agent="A06" project={project} run={run}>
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
          text={working ? "테스트를 통과한 버전을 따로 띄워 두 번에 나눠 살펴봅니다. 30분에서 1시간쯤 걸립니다." : undefined}
        />
      </AgentLayout>
    );
  }

  return (
    <AgentLayout side={side} title="QA">
      <ArtHead title="QA 결과" sub={qa.defect_count ? `결함 ${qa.defect_count}건` : "결함 없음"} />
      <Sheet>
        {Object.entries(qa.counts).map(([phase, counts]) => (
          <div key={phase} className={styles.numbers} aria-label={`${phase} 결과`}>
            <strong>{phase}</strong>
            {STATUS.filter(([k]) => counts[k]).map(([k, label]) => (
              <span key={k} className={k === "PASS" ? styles.pass : k === "FAIL" ? styles.fail : ""}>
                {label} {counts[k]}
              </span>
            ))}
          </div>
        ))}
        {qa.defects.length === 0 && <Nothing>찾은 결함이 없습니다.</Nothing>}
        {qa.defects.map((d) => (
          <section key={`${d.phase}-${d.id}-${d.name}`} className={styles.failure}>
            <h3>
              <Icon name="fail" size={17} />
              {d.name}
            </h3>
            {d.note && <p>{d.note}</p>}
            <small>
              {d.phase} · {d.id}
              {" · "}
              {d.issue_url ? (
                <a href={d.issue_url} target="_blank" rel="noreferrer">
                  GitHub 이슈 #{d.issue_url.split("/").pop()}
                </a>
              ) : (
                "이슈를 남기지 못함"
              )}
            </small>
          </section>
        ))}
      </Sheet>
    </AgentLayout>
  );
}
