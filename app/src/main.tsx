import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { noBrowserMenu } from "./lib/menu";
import "./styles.css";

window.addEventListener("contextmenu", noBrowserMenu);

ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
