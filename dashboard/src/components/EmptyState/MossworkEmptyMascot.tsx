import { MOSSWORK_EMPTY_MASCOT_SRC } from "../../assets/mascot";
import styles from "./EmptyState.module.less";

interface MossworkEmptyMascotProps {
  className?: string;
  /** Square edge in px; default 80. */
  size?: number;
}

/**
 * mosswork empty-state mascot image with shared sizing.
 * Use inside custom empty UIs or pass as ``EmptyState`` icon /
 * antd ``Empty`` ``image``.
 */
export function MossworkEmptyMascot({
  className,
  size = 80,
}: MossworkEmptyMascotProps) {
  return (
    <img
      src={MOSSWORK_EMPTY_MASCOT_SRC}
      alt=""
      draggable={false}
      className={className ? `${styles.mascot} ${className}` : styles.mascot}
      style={size === 80 ? undefined : { width: size, height: size }}
    />
  );
}
