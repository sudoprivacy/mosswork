import { LoadingState } from "../EmptyState";
import styles from "./PageLoading.module.less";

/** Suspense fallback for lazy route chunks, using the shared loading state. */
export default function PageLoading() {
  return (
    <div className={styles.host}>
      <LoadingState />
    </div>
  );
}
