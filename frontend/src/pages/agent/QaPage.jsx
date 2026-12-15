import { useState } from "react";
import { useOutletContext } from "react-router-dom";
import { getBlob, postJson } from "../../api/client";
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
const PART = { pass: "통과", fail: "문제 있음", error: "검사 중 오류", not_run: "하지 않음" }; // 의존성·정적·동적 보안 검사마다의 상태
const phaseName = (p) => (p === "보안" ? "의존성 보안" : p);
const STATUS = [
  ["PASS", "통과"],
  ["FAIL", "실패"],
  ["NOT_APPLICABLE", "해당 없음"],
  ["NOT_TESTED", "못 함"],
];

// A06 QA: 테스트를 통과한 커밋을 따로 띄워 실제 화면을 눌러 보고, 찾은 결함은 GitHub 이슈로 남긴다.
// 결함이 있으면 개발 담당이 여기서 고칠 결함을 골라 의견과 함께 개발(A03)로 보내거나, 고치지 않고 배포 승인으로 넘긴다.
export default function QaPage() {
  const { project, reloadProject, run, reloadRun } = useOutletContext();
  const [, error, data, reload] = useApi(`/projects/${project.id}/agents/A06`, POLL_MS);
  const refresh = () => Promise.all([reload(), reloadProject(), reloadRun()]);
  const [busy, actionError, act] = useAction(refresh);
  const [phase, setPhase] = useState(null); // 고른 단계 탭 (null이면 첫 단계)
  const [status, setStatus] = useState(null); // 고른 판정 탭 (null이면 실패가 있을 때 실패, 없으면 통과)
  const [picked, setPicked] = useState({ sha: null, items: {} }); // 개발로 보낼 결함 {결함 순서: 의견}. QA 커밋이 바뀌면 비운다

  if (!data) return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const qa = data.qa;
  const working = run.status === "running" && run.current_step === "A06";
  const failed = run.ask?.kind === "failed" && run.ask.agent === "A06";
  const reviewing = run.ask?.kind === "qa_review" && qa && run.input?.sha === qa.sha;
  const canReview = reviewing && run.ask.can_decide;
  const items = qa && picked.sha === qa.sha ? picked.items : {};
  const count = Object.keys(items).length;
  const toggle = (i) => {
    const next = { ...items };
    if (i in next) delete next[i];
    else next[i] = "";
    setPicked({ sha: qa.sha, items: next });
  };
  const setComment = (i, text) => setPicked({ sha: qa.sha, items: { ...items, [i]: text } });
  const sendReview = async () => {
    const picks = Object.entries(items).map(([i, comment]) => ({ index: Number(i), comment }));
    if (await act(() => postJson(`/projects/${project.id}/agents/A06/review`, { sha: qa.sha, picks }))) setPicked({ sha: null, items: {} });
  };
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
        // 예전 결과(security 없음)는 의존성만 검사했다
        ...(qa.security
          ? Object.entries(qa.security).map(([k, v]) => [k === "의존성" ? "의존성 보안" : k, [PART[v.status], v.reason].filter(Boolean).join(" · ")])
          : [["보안 검사", SECURITY[qa.security_status] ?? qa.security_status]]),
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
        {run.ask?.kind === "G4" && (
          <Button block className={styles.main} to={`/projects/${project.id}/agents/A05`}>
            배포 승인 화면 열기
          </Button>
        )}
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
          text={working ? "테스트를 통과한 버전을 따로 띄워 화면을 직접 눌러 보고, 의존성·소스 코드·실행 중인 화면의 보안을 검사합니다. 길면 1시간 넘게 걸립니다." : undefined}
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
        {reviewing && (
          <section className={styles.review} aria-label="고칠 결함 고르기">
            <p>
              <b>{canReview ? "고칠 결함을 골라 주세요" : "개발 담당이 고칠 결함을 고르는 중입니다"}</b>
              <small>
                체크한 결함은 적은 의견과 함께 개발로 보내 고칩니다. 고친 코드는 테스트와 QA를 다시 거칩니다. 하나도 고르지 않으면 고치지 않고 배포 승인으로
                넘어갑니다.
              </small>
            </p>
            <ul>
              {qa.defects.map((d, i) => (
                <li key={i} className={i in items ? styles.pickedDefect : ""}>
                  <label>
                    <input type="checkbox" checked={i in items} disabled={!canReview || busy} onChange={() => toggle(i)} />
                    <span>
                      <b>{d.name}</b>
                      {d.note && <span>{d.note}</span>}
                      <small>
                        {phaseName(d.phase)} · {d.id}
                        {d.issue_url && (
                          <>
                            {" · "}
                            <a href={d.issue_url} target="_blank" rel="noreferrer">
                              GitHub 이슈 #{d.issue_url.split("/").pop()}
                            </a>
                          </>
                        )}
                      </small>
                    </span>
                  </label>
                  {i in items && (
                    <textarea
                      aria-label={`${d.name}에 붙일 의견`}
                      placeholder="개발에 전할 의견 (선택). 예: 같은 시간대 예약은 저장하지 말고 안내 문구를 보여 주세요"
                      value={items[i]}
                      maxLength={1000}
                      rows={3}
                      disabled={busy}
                      autoFocus
                      onChange={(e) => setComment(i, e.target.value)}
                    />
                  )}
                </li>
              ))}
            </ul>
            {canReview && (
              <div>
                <Button disabled={busy} onClick={sendReview}>
                  {count ? `결함 ${count}건 개발로 보내기` : "고치지 않고 배포 승인으로 넘기기"}
                </Button>
              </div>
            )}
          </section>
        )}
        {!reviewing && data.review && (
          <section className={styles.reviewed}>
            <p>
              <b>
                {data.review.picks.length
                  ? `${data.review.by} 님이 결함 ${data.review.picks.length}건을 개발로 보냈습니다`
                  : `${data.review.by} 님이 결함을 확인하고 고치지 않고 배포 승인으로 넘겼습니다`}
              </b>
            </p>
            {data.review.picks.length > 0 && (
              <ul>
                {data.review.picks.map((p) => (
                  <li key={p.index}>
                    {p.name} <small>{p.id}</small>
                    {p.comment && <span>{p.comment}</span>}
                  </li>
                ))}
              </ul>
            )}
          </section>
        )}
        {phases.length > 0 && (
          <div className={styles.qaTabs}>
            <Tabs
              items={phases.map((p) => ({ value: p, label: phaseName(p), count: checks.filter((c) => c.phase === p).length }))}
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
        {phases.length > 0 && shown.length === 0 && <p className={styles.oldNote}>{phaseName(nowPhase)}에서 {nowLabel} 판정을 받은 항목이 없습니다.</p>}
        {shown.map((c, i) => {
          const issue = issueOf(c);
          return (
            // 보안 결함은 id가 모두 OSV이고 이름이 같을 수 있어(잠금 파일만 다름) 순서까지 key에 넣는다
            <section key={`${c.phase}-${c.id}-${c.name}-${i}`} className={`${styles.check} ${styles[`check_${c.status}`] ?? ""}`}>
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
