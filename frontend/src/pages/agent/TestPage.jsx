import { useState } from "react";
import { useOutletContext } from "react-router-dom";
import { postJson } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import { AgentLayout, ArtHead, Composer, Criteria, Decide, Log, Before, Sheet, useAction } from "../../components/agent/Agent";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Icon from "../../components/icon/Icon";
import Loading from "../../components/loading/Loading";
import styles from "./AgentPages.module.css";

// A04 테스트: 완료 조건마다 회차별 결과를 보고, 궁금한 것을 묻는다
export default function TestPage() {
  const { project, reloadProject, run, reloadRun } = useOutletContext();
  const path = `/projects/${project.id}/agents/A04`;
  const [, error, data, reload] = useApi(path, POLL_MS);
  const refresh = () => Promise.all([reload(), reloadProject(), reloadRun()]);
  const [busy, actionError, act] = useAction(refresh);
  const [asking, setAsking] = useState(""); // 답을 기다리는 질문
  const [picked, setPicked] = useState(null); // 통과로 바꾸려는 완료 조건
  const [reason, setReason] = useState("");

  if (!data) return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const working = run.status === "running" && run.current_step === "A04";
  const first = Math.max(0, data.rounds.length - 4); // 최근 네 번만
  const rounds = data.rounds.slice(first).map((r) => r.results);
  const last = Object.values(rounds.at(-1) ?? {});
  const confirmed = data.rounds.at(-1)?.confirmed ?? {}; // 사람이 직접 확인한 조건
  const reasons = data.rounds.at(-1)?.reasons ?? {}; // 마지막 검사에서 A04가 남긴 실패·미실행 이유
  const byHand = Object.keys(confirmed).length;
  const passed = last.filter((r) => r === "pass").length + byHand;
  // 검사 실패로 멈춘 실행에서 개발 담당만 실패(와 돌지 않은 필수 조건)를 직접 확인하고 통과로 바꿀 수 있다
  const canOverride = run.status === "failed" && ["test_failed", "fix_limit"].includes(run.failure?.kind) && project.roles.includes("developer");
  const all = data.features.flatMap((f) => f.criteria);
  const hits = all.filter((c) => rounds.some((r) => r[c.id] === "fail")); // 한 번이라도 실패한 조건
  // 마지막 검사에서 실패했고 사람이 확인하지도 않은 조건
  const failing = all.filter((c) => rounds.at(-1)?.[c.id] === "fail" && !confirmed[c.id]);
  // 테스트가 돌지 않은 필수 조건 (실행 오류 등). 실패처럼 고쳐야 다음 단계로 간다
  const notRun = all.filter((c) => c.required && rounds.at(-1)?.[c.id] === "not_run" && !confirmed[c.id]);
  // 다시 검사와 질문(유료 모델 호출)은 개발·배포 담당만. 다른 역할은 결과와 지난 대화를 보기만 한다
  const testerRole = project.roles.some((r) => r === "developer" || r === "deployer");
  // 재배포는 같은 커밋을 다시 올리는 실행이라 다시 검사할 코드가 없다 (서버도 거부한다)
  const canRetest = run.ask?.kind === "G4" && testerRole && !run.redeploy;
  const canAsk = testerRole;

  const handleAsk = async (body) => {
    setAsking(body);
    const ok = await act(() => postJson(`${path}/messages`, { body }));
    setAsking("");
    return ok;
  };

  const handlePick = (c) => {
    setPicked(c);
    setReason("");
  };
  const handleOverride = async (e) => {
    e.preventDefault();
    if (await act(() => postJson(`${path}/override`, { ac_id: picked.id, reason }))) handlePick(null);
  };

  const side = (
    <>
      <Log
        messages={data.messages}
        refs={hits.map((c) => c.condition)}
        empty="개발이 끝나면 완료 조건을 하나씩 검사합니다."
        working={asking ? "검사 기록을 확인하고 있습니다" : working && "완료 조건을 검사하고 있습니다"}
      />
      <ErrorBox error={actionError} />
      {rounds.length > 0 && canAsk && (
        <Composer placeholder="검사 결과를 물어보세요" disabled={busy || Boolean(asking)} maxLength={1000} onSend={handleAsk} />
      )}
      <Decide agent="A04" project={project} run={run} reload={refresh}>
        <Button block className={styles.main} to={`/projects/${project.id}/agents/A05`}>
          배포 승인 화면 열기
        </Button>
      </Decide>
    </>
  );

  return (
    <AgentLayout side={side}>
      {rounds.length === 0 ? (
        <Before agent="A04" project={project} run={run} title={working ? "완료 조건을 검사하고 있어요" : "완료 조건별 결과를 여기서 봅니다"} />
      ) : (
        <>
          <ArtHead title="검사 결과" sub={`${data.rounds.length}차 검사`}>
            {canRetest && (
              <Button variant="secondary" disabled={busy} onClick={() => act(() => postJson(`${path}/retest`))}>
                다시 검사
              </Button>
            )}
          </ArtHead>
          <Sheet>
            <div className={styles.numbers} aria-label="검사 결과 요약">
              <strong>배포 전 검사 {last.length}개</strong>
              <span className={styles.pass}>
                통과 {passed}
                {byHand > 0 && ` (직접 확인 ${byHand})`}
              </span>
              <span className={failing.length ? styles.fail : ""}>실패 {failing.length}</span>
              {/* 직접 확인한 조건은 통과에 들어가므로 미실행에서는 뺀다 (실패 개수와 같은 방식) */}
              <span>미실행 {Object.entries(rounds.at(-1) ?? {}).filter(([id, r]) => r === "not_run" && !confirmed[id]).length}</span>
              <span className={styles.rounds}>
                {rounds.map((_, i) => (
                  <i key={i}>{first + i + 1}차</i>
                ))}
              </span>
            </div>
            {canOverride && data.ready && (
              <section className={styles.confirm}>
                <p>
                  <b>필수 완료 조건이 모두 통과입니다</b>
                  <small>직접 확인한 {byHand}개를 포함합니다. 확정하면 검사를 마치고 다음 단계로 넘어갑니다.</small>
                </p>
                <Button disabled={busy} onClick={() => act(() => postJson(`${path}/confirm`))}>
                  검사 결과 확정
                </Button>
              </section>
            )}
            {[...failing, ...notRun].map((c) => (
              <section key={c.id} className={styles.failure}>
                <h3>
                  <Icon name="fail" size={17} />
                  {data.features.find((f) => f.criteria.includes(c))?.name} · {failing.includes(c) ? "실패" : "테스트가 돌지 않음"}
                </h3>
                <p>{c.condition}</p>
                {reasons[c.id] && (
                  <dl className={styles.why}>
                    <dt>{failing.includes(c) ? "실패 이유" : "돌지 않은 이유"}</dt>
                    <dd>{reasons[c.id]}</dd>
                  </dl>
                )}
                <small>{c.id}</small>
              </section>
            ))}
            <Criteria
              features={data.features}
              hits={hits.map((c) => c.id)}
              rounds={rounds}
              confirmed={confirmed}
              picking={picked?.id}
              onPick={canOverride ? handlePick : undefined}
            />
          </Sheet>
          {picked && (
            <form className={styles.override} onSubmit={handleOverride}>
              <label htmlFor="override-reason">
                <b>{picked.condition}</b>
                직접 확인한 내용을 적으면 이 조건을 통과로 봅니다. 검사 결과는 그대로 남고, 누가 왜 바꿨는지 기록됩니다. 필수 조건이 모두 통과가 되면 검사 결과를 확정해 다음 단계로 넘깁니다.
              </label>
              <input id="override-reason" value={reason} onChange={(e) => setReason(e.target.value)} maxLength={500} placeholder="예: 화면에서 직접 대여해 보고 이름과 반납 예정일이 나오는 것을 확인" autoFocus />
              <div>
                <Button type="button" variant="secondary" disabled={busy} onClick={() => handlePick(null)}>
                  취소
                </Button>
                <Button type="submit" disabled={busy || !reason.trim()}>
                  통과로 바꾸기
                </Button>
              </div>
            </form>
          )}
        </>
      )}
    </AgentLayout>
  );
}
