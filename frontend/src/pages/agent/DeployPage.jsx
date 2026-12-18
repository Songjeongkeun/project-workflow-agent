import { useState } from "react";
import { Link, useOutletContext } from "react-router-dom";
import { postJson } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import { AgentLayout, ArtHead, Criteria, Decide, Before, Log, Sheet, useAction } from "../../components/agent/Agent";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Loading from "../../components/loading/Loading";
import { sentText } from "../../utils/agents";
import { shortSha } from "../../utils/labels";
import styles from "./AgentPages.module.css";

const STEPS = [
  ["GitHub에 올리기", "승인한 커밋만 올립니다"],
  ["서버에서 실행", "테스트 서버에 띄웁니다"],
  ["응답 확인", "첫 화면과 커밋이 맞으면 배포가 끝납니다"],
];

const passText = (results, confirmed = {}) => {
  const all = Object.values(results);
  const passed = all.filter((r) => r === "pass").length + Object.keys(confirmed).length;
  const byHand = Object.keys(confirmed).length;
  return (passed === all.length ? `${passed}개 모두 통과` : `${all.length}개 중 ${passed}개 통과`) + (byHand ? ` (${byHand}개는 직접 확인)` : "");
};

// https 페이지 안에는 http 페이지를 띄울 수 없다 (브라우저가 혼합 콘텐츠로 막아 빈칸이 된다)
const framable = (url) => !(window.location.protocol === "https:" && /^http:/i.test(url || ""));

// A05 배포: 대화 없이 내용을 확인하고 승인한다. 끝나면 실행 중인 서비스를 보인다
export default function DeployPage() {
  const { project, reloadProject, run, reloadRun } = useOutletContext();
  const [, error, data, reload] = useApi(`/projects/${project.id}/agents/A05`, POLL_MS);
  const refresh = () => Promise.all([reload(), reloadProject(), reloadRun()]);
  const [busy, actionError, act] = useAction(refresh);
  const [rejecting, setRejecting] = useState(false);
  const [comment, setComment] = useState("");

  if (!data) return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const { ask } = run;
  const waiting = ask?.kind === "G4";
  const running = run.status === "running" && run.current_step === "A05";
  const failed = ask?.kind === "failed" && ask.agent === "A05";
  const done = run.status === "done";
  const repo = data.target?.repository;
  const repoUrl = repo && `https://github.com/${repo}`;

  if (!waiting && !running && !failed && !done) {
    return (
      <AgentLayout side={<Log messages={[]} empty="테스트를 모두 통과하면 배포 담당자에게 승인을 요청해요." />}>
        <Before agent="A05" project={project} run={run} title="아직 배포된 서비스가 없어요" />
      </AgentLayout>
    );
  }

  const closeReject = () => {
    setRejecting(false);
    setComment("");
  };
  const decide = async (decision) => {
    const ok = await act(() => postJson(`/approvals/${ask.approval_id}/${decision}`, { target_hash: ask.target_hash, comment }));
    if (ok) closeReject();
  };

  const title = done
    ? "서비스가 실행 중입니다"
    : running
      ? "배포하고 있습니다"
      : failed
        ? "배포를 마치지 못했습니다"
        : "이 버전을 배포할까요?";
  // 개발 담당이 QA 결함을 보고 고치지 않기로 했으면 G4에서 그 결정을 보여 준다
  const notFixed = data.qa_review && !data.qa_review.picks.length && data.qa?.defect_count > 0;
  const qaDecision = notFixed && `${data.qa_review.by} 님이 고치지 않기로 함, ${sentText(data.qa_review.at)}`;
  const facts = done
    ? [
        ["주소", run.deployment_url?.replace(/^https?:\/\//, "")],
        ["승인", data.approval && `${data.approval.name}, ${sentText(data.approval.created_at)}`],
        ["배포 확인", data.check || (Object.keys(data.post).length ? `배포 후 검사 ${passText(data.post)}` : null)],
        ["QA", data.qa?.summary],
        ["QA 결정", qaDecision],
        ["저장소", repo],
        ["Slack으로 알린 곳", data.notified.join(", ")],
      ]
    : [
        ["배포할 곳", data.target?.url?.replace(/^https?:\/\//, "")],
        ["저장소", repo],
        ["커밋", shortSha(data.sha)],
        ["QA", data.qa?.summary],
        ["QA 결정", qaDecision],
        ["멈춘 이유", failed && run.failure?.reason],
      ];

  const side = (
    <>
      <h2 className={styles.deployTitle}>{title}</h2>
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
      {data.qa?.defect_count > 0 && !done && (
        <Link className={styles.quietLink} to={`/projects/${project.id}/agents/A06`}>
          QA 결함 {data.qa.defect_count}건 보기
        </Link>
      )}
      <ErrorBox error={actionError} />
      {done && (
        <>
          <a className={`${styles.linkButton} ${styles.open}`} href={run.deployment_url} target="_blank" rel="noreferrer">
            서비스 열기
          </a>
          {repoUrl && (
            <a className={styles.quietLink} href={repoUrl} target="_blank" rel="noreferrer">
              GitHub 열기
            </a>
          )}
        </>
      )}
      <Decide agent="A05" project={project} run={run} reload={refresh} note={waiting && ask.blocked}>
        {rejecting ? (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              decide("reject");
            }}
          >
            <textarea
              autoFocus
              rows={3}
              aria-label="반려하는 이유"
              placeholder={
                run.redeploy ? "반려하는 이유를 적어 주세요. 이번 재배포만 취소하고 지금 떠 있는 서비스는 그대로 둡니다" : "고칠 내용을 적으면 개발 에이전트가 다시 고칩니다"
              }
              value={comment}
              onChange={(e) => setComment(e.target.value)}
            />
            <Button block className={styles.main} disabled={busy || !comment.trim()}>
              {run.redeploy ? "반려하고 재배포 취소" : "반려하고 다시 고치기"}
            </Button>
            <button type="button" className={styles.quietLink} onClick={closeReject}>
              취소
            </button>
          </form>
        ) : (
          <>
            <Button block className={styles.main} disabled={busy || Boolean(ask?.blocked)} onClick={() => decide("approve")}>
              배포 승인
            </Button>
            <button type="button" className={styles.quietLink} onClick={() => setRejecting(true)}>
              반려
            </button>
          </>
        )}
      </Decide>
    </>
  );

  if (done) {
    return (
      <AgentLayout side={side} title="배포">
        <Sheet className={styles.web}>
          <p>{run.deployment_url}</p>
          {framable(run.deployment_url) ? (
            <iframe title="실행 중인 서비스" src={run.deployment_url} />
          ) : (
            <div className={styles.unframed}>
              <b>이 화면 안에서는 서비스를 띄울 수 없어요</b>
              <span>Orbit은 https, 배포한 서비스는 http 주소라 브라우저가 보안 때문에 막습니다. 새 창에서는 그대로 열립니다.</span>
              <a className={`${styles.linkButton} ${styles.open}`} href={run.deployment_url} target="_blank" rel="noreferrer">
                새 창에서 열기
              </a>
            </div>
          )}
        </Sheet>
      </AgentLayout>
    );
  }
  return (
    <AgentLayout side={side} title="배포">
      <ArtHead title="배포할 내용" sub={`완료 조건 ${passText(data.results, data.confirmed)}`} />
      <Sheet className={styles.fit}>
        <Criteria features={data.features} rounds={[data.results]} confirmed={data.confirmed} />
      </Sheet>
      <h2 className={styles.nextTitle}>{waiting ? "승인하면 이 순서로 배포합니다" : "배포 순서"}</h2>
      <ol className={styles.next}>
        {STEPS.map(([name, text], i) => (
          <li key={name}>
            <i>{i + 1}</i>
            <b>{name}</b>
            <span>{text}</span>
          </li>
        ))}
      </ol>
    </AgentLayout>
  );
}
