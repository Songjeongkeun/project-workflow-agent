import { Link, useLocation } from "react-router-dom";
import { AGENTS, currentAgent, namesText, WAIT_FOR } from "../../utils/agents";
import styles from "./Orbit.module.css";

// 위쪽 줄 아래의 여섯 단계. 밝은 점 = 지금 일이 있는 단계, 굵은 글자 = 보고 있는 화면, 노란 글자 = 사람을 기다리는 단계
export default function Orbit({ project, run }) {
  const { pathname } = useLocation();
  const done = run?.status === "done" && !run.ask;
  const now = AGENTS.findIndex((a) => a.id === currentAgent(run));

  return (
    <nav aria-label="단계">
      <ol className={styles.phases}>
        {AGENTS.map((a, i) => {
          const open = pathname.endsWith(`/agents/${a.id}`);
          const waiting = run?.ask?.agent === a.id;
          const skipped = run?.steps.find((s) => s.agent === a.id)?.status === "skipped";
          const current = i === now && !done;
          let note = "";
          if (waiting) note = `${namesText(run.ask)} ${WAIT_FOR[run.ask.kind]} 대기`;
          else if (skipped) note = "건너뜀";
          else if (done && a.id === "A05") note = "실행 중";
          else if (current && run?.status === "running") note = "작업 중";
          else if (open && i < now) note = "완료";
          else if (open && i > now) note = "보는 중";
          const state = [current && styles.current, (i < now || done) && styles.done, waiting && styles.wait, open && styles.open];
          return (
            <li key={a.id} className={state.filter(Boolean).join(" ")}>
              <Link to={`/projects/${project.id}/agents/${a.id}`} aria-current={open ? "page" : current ? "step" : undefined}>
                <span>{a.name}</span>
                {note && <small>{note}</small>}
              </Link>
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
