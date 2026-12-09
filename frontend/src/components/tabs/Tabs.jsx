import styles from "./Tabs.module.css";

// 밑줄 탭 (선택한 탭은 남색 글씨와 2px 밑줄)
// items = [{ value, label, count }], value = 선택한 값, onChange(value). count를 주면 이름 옆에 작은 숫자로 보인다
export default function Tabs({ items, value, onChange }) {
  return (
    <div className={styles.tabs} role="tablist">
      {items.map((item) => (
        <button
          key={item.value}
          type="button"
          role="tab"
          aria-selected={item.value === value}
          className={`${styles.tab} ${item.value === value ? styles.active : ""}`}
          onClick={() => onChange(item.value)}
        >
          {item.label}
          {item.count != null && <b>{item.count}</b>}
        </button>
      ))}
    </div>
  );
}
