import { RUN_STATUS_LABEL } from "../../utils/labels";
import Icon from "../icon/Icon";
import styles from "./StatusBadge.module.css";

const ICON = { running: "play", waiting_input: "clock", waiting_approval: "clock", failed: "fail", done: "check" };

// 실행 상태 표시 (진행 중, 승인 대기, 완료 ...)
export default function StatusBadge({ status }) {
  return (
    <span className={`${styles.badge} ${styles[status]}`}>
      {ICON[status] && <Icon name={ICON[status]} size={14} />}
      {RUN_STATUS_LABEL[status]}
    </span>
  );
}
