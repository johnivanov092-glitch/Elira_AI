import WorkspaceShell from "./workspace/WorkspaceShell";
import { HelpnetWorkspace } from "./workspace/HelpnetWorkspace";
import ToastHost from "./components/ToastHost";
import "./styles.css";

export default function App() {
  if (new URLSearchParams(window.location.search).get("view") === "helpnet") {
    return <HelpnetWorkspace />;
  }
  return (
    <>
      <WorkspaceShell />
      <ToastHost />
    </>
  );
}
