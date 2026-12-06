import { Outlet, useOutletContext } from "react-router-dom";
import useApi, { POLL_MS } from "../../hooks/useApi";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Loading from "../../components/loading/Loading";
import Orbit from "../../components/orbit/Orbit";
import styles from "./ProjectLayout.module.css";

// 프로젝트 안의 화면들: 다섯 단계 궤도 + 본문
// 하위 화면은 useOutletContext()로 { project, reloadProject, run, reloadRun }을 받는다.
// project = { id, name, is_owner, has_ui, roles, run_id, status, current_step }
// run = { run_id, status, current_step, steps, ask, deployment_url, ... }, ask = 지금 사람을 기다리는 일
export default function ProjectLayout() {
  const { project, projectError, reloadProject } = useOutletContext();
  const [, runError, run, reloadRun] = useApi(project ? `/projects/${project.id}/run` : null, POLL_MS);

  const error = projectError ?? runError;
  if (!project || !run) {
    return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;
  }
  return (
    <>
      <Orbit project={project} run={run} />
      <Outlet context={{ project, reloadProject, run, reloadRun }} />
    </>
  );
}
