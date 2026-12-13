// 에이전트 여섯 단계와 "사람을 기다리는 일"에 쓰는 말
import { ROLE_LABEL } from "./labels";

export const AGENTS = [
  { id: "A01", name: "기획" },
  { id: "A02", name: "화면 설계" },
  { id: "A03", name: "개발" },
  { id: "A04", name: "테스트" },
  { id: "A06", name: "QA" },
  { id: "A05", name: "배포" },
];

// ask.kind → 무엇을 기다리는지
export const WAIT_FOR = { G1: "확정", scope: "범위 확인", G2: "승인", G3: "확인", qa_review: "결함 확인", G4: "승인", failed: "확인" };
export const ASKED_FOR = {
  G1: "확정을",
  scope: "범위 확인을",
  G2: "승인을",
  G3: "확인을",
  qa_review: "QA 결함 확인을",
  G4: "배포 승인을",
  failed: "확인을",
};

// 지금 일이 있는 단계. 무효가 된 실행은 변경 요청으로 기획부터 다시 하는 중이다
export function currentAgent(run) {
  if (!run) return "A01";
  if (run.ask) return run.ask.agent;
  if (run.status === "done") return "A05";
  return run.status === "void" ? "A01" : run.current_step ?? "A01";
}

// "박지원" 또는 "박지원 외 1명". 맡은 사람이 없으면 "디자인 담당"
export function namesText(ask, names = ask.names) {
  if (!names.length) return `${ROLE_LABEL[ask.role]} 담당`;
  return names.length > 1 ? `${names[0]} 외 ${names.length - 1}명` : names[0];
}

// "오늘 10:12", 다른 날이면 "12월 3일 10:12"
export function sentText(iso) {
  const d = new Date(iso);
  const time = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  const today = d.toDateString() === new Date().toDateString();
  return `${today ? "오늘" : `${d.getMonth() + 1}월 ${d.getDate()}일`} ${time}`;
}
