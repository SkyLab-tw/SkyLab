import { useContext, useEffect, useRef } from "react";
import { LayoutContext } from "../layout/layoutContext";

// Callers explicitly select non-sensitive facts; never scrape the form or DOM.
export default function useAiScreen(id, state) {
  const { registerSurface } = useContext(LayoutContext);
  const snapshot = useRef(state);
  snapshot.current = state;
  useEffect(() => {
    registerSurface(id, {
      getState: () => snapshot.current,
    });
    return () => registerSurface(id, null);
  }, [id, registerSurface]);
}
