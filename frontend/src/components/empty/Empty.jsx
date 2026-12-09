import styles from "./Empty.module.css";

// 비었을 때 보여 주는 상자
// title을 주면 큰 빈 화면(그림, 제목, 설명, 버튼)으로 보인다. picture = <Scene /> 또는 <Journey />
export default function Empty({ picture, title, description, action, children }) {
  if (title) {
    return (
      <div className={styles.large}>
        {picture}
        <p className={styles.title}>{title}</p>
        {description && <p className={styles.description}>{description}</p>}
        {action && <div className={styles.action}>{action}</div>}
      </div>
    );
  }
  return <div className={styles.empty}>{children}</div>;
}
