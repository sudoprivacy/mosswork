import { useTranslation } from "react-i18next";
import BrandLockup from "../../components/BrandLockup";
import styles from "./Login.module.less";

export default function LoginIntro() {
  const { t } = useTranslation();
  return (
    <aside className={styles.signInIntro}>
      <BrandLockup login className={styles.signInBrand} />
      <h1>{t("workbenchUi.signInHeading")}</h1>
      <p>{t("workbenchUi.description")}</p>
    </aside>
  );
}
