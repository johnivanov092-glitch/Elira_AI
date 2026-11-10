import sparkLogo from "../assets/elira-spark.svg";

/** One approved Spark identity for the sidebar, welcome screen and companion.
 *  Keep the existing className/id API; the shared asset contains the original artwork. */
export function EliraMark({ className, id = "elira-mark" }: { className?: string; id?: string }) {
  return (
    <svg
      viewBox="0 0 64 64"
      className={className}
      role="img"
      aria-label="Elira"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
    >
      <image id={`${id}-spark`} href={sparkLogo} width="64" height="64" />
    </svg>
  );
}
