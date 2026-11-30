import { useId } from "react";
import { trainingService } from "../../../services/trainingService";
import { bindStyles } from "../../../presentation";
import styles from "./AlgorithmSelector.module.css";

type Props = { value: string; onChange: (value: string) => void; disabled?: boolean };

export default function AlgorithmSelector({ value, onChange, disabled }: Props) {
  const cx = bindStyles(styles);
  const id = useId();
  return (
    <section data-v-algorithm-selector="" className={cx("configuration-section")}>
      <label data-v-algorithm-selector="" htmlFor={id} className={cx("configuration-label")}>
        Training Pipeline
      </label>
      <select id={id} value={value} onChange={(event) => onChange(event.target.value)} disabled={disabled}>
        {trainingService.getAvailableAlgorithms().map((algorithm) => (
          <option key={algorithm.id} value={algorithm.id}>{algorithm.name}</option>
        ))}
      </select>
      <p data-v-algorithm-selector="">
        {value === "geometry_auto"
          ? "Selects among geometry (30), geometry with motion (47), and symmetric (20) features using three inner participant folds. Tests 12 model settings and tunes the decision threshold inside training data. Grouped K-Fold runs five outer folds across three seeds. Accuracy is exploratory and may differ from the earlier 80.8% result."
          : "Uses selected FPPA features and your XGBoost settings."}
      </p>
    </section>
  );
}
