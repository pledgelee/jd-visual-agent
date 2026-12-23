import { createRoot } from "react-dom/client";
import "./styles.css";

function App() {
  return (
    <main className="workspace">
      <h1>京东新品视觉智能体</h1>
      <nav aria-label="工作台">
        <a href="/generation">打开模型生图工作台</a>
      </nav>
    </main>
  );
}

const root = document.getElementById("root");

if (root) {
  createRoot(root).render(<App />);
}
