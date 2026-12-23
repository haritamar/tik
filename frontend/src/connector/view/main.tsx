import "@mantine/core/styles/baseline.css";
import "@mantine/core/styles/default-css-variables.css";
import "@mantine/core/styles/global.css";
import "@mantine/core/styles/UnstyledButton.css";
import "@mantine/core/styles/Button.css";
import "@mantine/core/styles/Loader.css";
import "@mantine/core/styles/Text.css";

import { createRoot } from "react-dom/client";

import { connect } from "./host";
import { View } from "./View";

const root = document.getElementById("root");
if (!root) throw new Error("missing #root");
createRoot(root).render(<View host={connect(window, "1")} />);
