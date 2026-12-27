import "@testing-library/jest-dom/vitest";

import { configure } from "@testing-library/react";

// The default of one second is too short for the first render on a busy machine.
configure({ asyncUtilTimeout: 5_000 });

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
