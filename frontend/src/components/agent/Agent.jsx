import { useContext, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { postJson } from "../../api/client";
import { AuthContext } from "../../context/AuthContext";
import { AGENTS, ASKED_FOR, currentAgent, namesText, sentText } from "../../utils/agents";
import Button from "../button/Button";
import Icon from "../icon/Icon";
import Scene from "../scene/Scene";
import styles from "./Agent.module.css";

// 에이전트 화면 여섯 개가 같이 쓰는 부품
// 왼쪽(children) = 결과물, 오른쪽(side) = 말하고 정하는 곳
// title = 오른쪽 맨 위 제목
export function AgentLayout({ side, title = "프로젝트 대화", children }) {
  return (
    <div className={styles.layout}>
      <section className={styles.art}>{children}</section>
      <aside className={styles.side} aria-label={title}>
        <header className={styles.sideHead}>
          <Icon name="chat" size={18} />
          <h2>{title}</h2>
        </header>
        {side}
      </aside>
    </div>
  );
}

// 버튼 하나를 처리하는 동안 막고, 끝나면 화면을 다시 불러온다. 사용: const [busy, error, act] = useAction(reload)
export function useAction(reload) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const act = async (action) => {
    setBusy(true);
    setError("");
    try {
      await action();
      return true;
    } catch (e) {
      setError(e.message);
      return false;
    } finally {
      await reload();
      setBusy(false);
    }
  };
  return [busy, error, act];
}

// 글에서 refs에 있는 말을 노랗게 표시한다 (왼쪽 결과물의 같은 항목도 노랗다)
function Marked({ text, refs }) {
  const words = refs.filter(Boolean).sort((a, b) => b.length - a.length);
  if (!words.length) return text;
  const pattern = new RegExp(`(${words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`);
  return text.split(pattern).map((part, i) => (i % 2 ? <mark key={i}>{part}</mark> : part));
}

// 긴 글은 앞부분만 보이고 나머지는 접는다. 빈 줄이 있으면 그 앞까지(예: 실패 이유 한 줄), 없으면 첫 줄까지 보인다
function splitLong(body) {
  if (body.length <= 300) return [body, ""];
  const blank = body.indexOf("\n\n");
  const at = blank > 0 && blank <= 300 ? blank : body.indexOf("\n");
  if (at <= 0 || at > 300) return [body, ""];
  return [body.slice(0, at), body.slice(at).trim()];
}

function AgentMessage({ m, refs }) {
  const [head, rest] = splitLong(m.body);
  return (
    <div className={styles.agent}>
      <small>Orbit</small>
      <p className={m.failed ? styles.failed : ""}>
        <Marked text={head} refs={refs} />
      </p>
      {rest && (
        <details className={styles.more}>
          <summary>자세히 보기</summary>
          <p>
            <Marked text={rest} refs={refs} />
          </p>
        </details>
      )}
    </div>
  );
}

// 대화. messages = [{ id, sender, author, body, failed }], working = 지금 하고 있는 일
export function Log({ messages, refs = [], working, empty }) {
  const { me } = useContext(AuthContext);
  const box = useRef(null);
  useEffect(() => {
    box.current.scrollTop = box.current.scrollHeight;
  }, [messages.length, working]);
  const lastAgent = messages.findLast((m) => m.sender === "agent");

  return (
    <div className={styles.log} ref={box} tabIndex={0} aria-label="대화">
      {messages.length === 0 && !working && (
        <div className={styles.agent}>
          <small>Orbit</small>
          <p>{empty}</p>
        </div>
      )}
      {messages.map((m) =>
        m.sender === "agent" ? (
          <AgentMessage key={m.id} m={m} refs={m === lastAgent ? refs : []} />
        ) : (
          <div key={m.id} className={styles.user}>
            <small>{m.author === me.name ? "나" : m.author}</small>
            {m.body.length > 300 ? (
              <details>
                <summary>{m.body.trim().split("\n")[0]}</summary>
                <p>{m.body}</p>
              </details>
            ) : (
              <p>{m.body}</p>
            )}
          </div>
        ),
      )}
      {working && <p className={styles.quiet}>{working}</p>}
    </div>
  );
}

// 입력창. Enter는 보내기, Shift + Enter는 줄바꿈. onSend(text)가 true를 돌려주면 비운다
// label = 입력창 위에 적는 말 (무엇에 대한 요청인지)
export function Composer({ placeholder, disabled, onSend, label, maxLength }) {
  const [text, setText] = useState("");
  const send = async (e) => {
    e?.preventDefault();
    if (!disabled && text.trim() && (await onSend(text.trim()))) setText("");
  };
  return (
    <form className={styles.composer} onSubmit={send}>
      {label && (
        <p>
          <Icon name="frame" size={14} />
          {label}
        </p>
      )}
      <textarea
        rows={2}
        aria-label={placeholder}
        placeholder={placeholder}
        value={text}
        disabled={disabled}
        maxLength={maxLength}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) send(e);
        }}
      />
      <div>
        <small>Shift + Enter로 줄바꿈</small>
        <button disabled={disabled || !text.trim()}>보내기</button>
      </div>
    </form>
  );
}

// 오른쪽 맨 아래: 이 단계가 사람을 기다리면 Slack 요청 상태와 결정 버튼, 끝났으면 다음 단계로 가는 버튼
// children = 결정할 사람에게만 보이는 버튼
export function Decide({ agent, project, run, reload, children, note }) {
  const [busy, error, act] = useAction(reload);
  const ask = run.ask;
  const mine = ask && (ask.agent === agent || (["A04", "A06"].includes(agent) && ask.kind === "G4"));

  if (!mine) {
    const i = AGENTS.findIndex((a) => a.id === agent);
    const passed = i < AGENTS.findIndex((a) => a.id === currentAgent(run));
    const next = AGENTS.slice(i + 1).find((a) => run.steps.find((s) => s.agent === a.id)?.status !== "skipped");
    if (!passed || !next) return null;
    return (
      <Button block className={styles.go} to={`/projects/${project.id}/agents/${next.id}`}>
        {next.name} 보기
      </Button>
    );
  }

  const { slack } = ask;
  const who = `${namesText(ask, slack?.names.length ? slack.names : ask.names)}${ask.names.length ? " 님" : ""}`;
  let title = ask.names.length ? `${who}의 ${ASKED_FOR[ask.kind]} 기다립니다` : `${who}이 없습니다`;
  let sub = ask.names.length ? "" : "멤버에서 담당을 정해 주세요.";
  if (slack?.status === "sent") {
    title = `${who}에게 Slack으로 ${ASKED_FOR[ask.kind]} 요청했습니다`;
    sub = `${sentText(slack.sent_at)}에 보냄`;
  } else if (slack) {
    sub = slack.status === "failed" ? "Slack 메시지를 보내지 못했습니다." : "Slack으로 알리는 중입니다.";
  }

  let buttons = children;
  if (ask.kind === "failed" && ask.can_decide) {
    const redevelop = (
      <Button block className={styles.go} disabled={busy} onClick={() => act(() => postJson(`/runs/${run.run_id}/retry`))}>
        {["test_failed", "fix_limit"].includes(run.failure?.kind) ? "다시 개발" : "다시 시도"}
      </Button>
    );
    // 테스트가 하나도 돌지 않았으면(테스트 환경 문제일 수 있다) A03 없이 같은 커밋을 다시 검사할 수도 있다
    buttons = run.failure?.nothing_ran ? (
      <>
        <Button block className={styles.go} disabled={busy} onClick={() => act(() => postJson(`/runs/${run.run_id}/retry`, { retest: true }))}>
          다시 검사
        </Button>
        <Button block variant="secondary" className={styles.again} disabled={busy} onClick={() => act(() => postJson(`/runs/${run.run_id}/retry`))}>
          다시 개발
        </Button>
      </>
    ) : (
      redevelop
    );
  } else if (!ask.can_decide) {
    buttons = slack?.status === "sent" && (
      <Button block variant="secondary" className={styles.again} disabled={busy} onClick={() => act(() => postJson(`/projects/${project.id}/remind`))}>
        Slack으로 다시 알리기
      </Button>
    );
  }
  return (
    <div className={styles.ask}>
      <p>
        <b>{title}</b>
        {sub && <small>{sub}</small>}
        {note && <small>{note}</small>}
        {error && <small role="alert" className={styles.failed}>{error}</small>}
      </p>
      {buttons}
    </div>
  );
}

// 결과물 제목 줄
export function ArtHead({ title, sub, children }) {
  return (
    <header className={styles.head}>
      <h1>{title}</h1>
      {sub && <span>{sub}</span>}
      <div>{children}</div>
    </header>
  );
}

export function Sheet({ className = "", children }) {
  return <div className={`${styles.sheet} ${className}`}>{children}</div>;
}

// 아직 보여 줄 것이 없을 때
export function Nothing({ children }) {
  return <p className={styles.nothing}>{children}</p>;
}

// 이 단계의 결과물이 나오기 전: 무엇이 나올지, 지금은 어느 단계에서 무엇을 기다리는지
export function Before({ agent, project, run, title, text, working }) {
  const now = AGENTS.find((a) => a.id === currentAgent(run));
  const here = now.id === agent;
  const ask = run.ask;
  let status = text;
  if (!here && ask) status = `지금은 ${now.name} 단계에서 ${namesText(ask)}${ask.names.length ? " 님" : ""}의 ${ASKED_FOR[ask.kind]} 기다립니다.`;
  else if (!here) status = `지금은 ${now.name} 단계입니다.`;
  return (
    <div className={styles.before}>
      <Scene thing={agent} moving={working ?? (here && !ask && run.status === "running")} />
      <h1>{title}</h1>
      {status && <p>{status}</p>}
      {!here && (
        <Button variant="secondary" to={`/projects/${project.id}/agents/${now.id}`}>
          {now.name} 보기
          <Icon name="arrow" size={15} />
        </Button>
      )}
    </div>
  );
}

// 기획부터 배포까지 같이 쓰는 완료 조건 목록
// features = [{ id, name, note, criteria: [{ id, condition }] }], hits = 노랗게 표시할 조건 ID, rounds = 검사 회차별 { 조건 ID: 결과 }
// confirmed = 마지막 회차에서 사람이 직접 확인한 조건 { 조건 ID: { by, reason } }
// onPick을 주면 마지막 회차의 실패를 고를 수 있는 칸으로 보여 준다. picking = 지금 바꾸려는 조건 ID
const RESULT = { pass: "통과", fail: "실패", not_run: "미실행" };
export function Criteria({ features, hits = [], rounds = [], confirmed = {}, picking, onPick }) {
  const cell = (c, r, i) => {
    const last = i === rounds.length - 1;
    const by = last && confirmed[c.id];
    if (by) {
      return (
        <i key={i} className={styles.byHand} title={`${by.by}: ${by.reason}`}>
          확인함
        </i>
      );
    }
    // 실패한 조건과, 테스트가 돌지 않은 필수 조건을 고를 수 있다
    const pickable = r[c.id] === "fail" || (r[c.id] === "not_run" && c.required);
    if (last && pickable && onPick) {
      return (
        <select key={i} className={styles.pick} aria-label={`${c.condition} 결과`} value={picking === c.id ? "pass" : r[c.id]} onChange={(e) => onPick(e.target.value === "pass" ? c : null)}>
          <option value={r[c.id]}>{RESULT[r[c.id]]}</option>
          <option value="pass">통과</option>
        </select>
      );
    }
    return (
      <i key={i} className={r[c.id] === "fail" ? styles.bad : r[c.id] === "pass" ? "" : styles.none}>
        {RESULT[r[c.id]] ?? "-"}
      </i>
    );
  };

  return (
    <div className={styles.list}>
      {features.map((f) => (
        <div key={f.id ?? f.name} className={styles.group}>
          <h3>
            {f.name}
            {f.note && <small>{f.note}</small>}
          </h3>
          <ul>
            {f.criteria.map((c) => (
              <li key={c.id} className={hits.includes(c.id) ? styles.hit : ""}>
                <span>{c.condition}</span>
                {rounds.map((r, i) => cell(c, r, i))}
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  );
}
