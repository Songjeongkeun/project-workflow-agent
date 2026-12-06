import { Navigate, useOutletContext } from "react-router-dom";
import { currentAgent } from "../../utils/agents";

// 프로젝트를 열면 지금 일이 있는 단계로 보낸다
export default function CurrentAgent() {
  const { run } = useOutletContext();
  return <Navigate to={`agents/${currentAgent(run)}`} replace />;
}
