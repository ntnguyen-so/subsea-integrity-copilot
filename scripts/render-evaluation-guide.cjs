const { renderGuides } = require("./render-system-guide.cjs");

renderGuides(["EVALUATION_DEEP_DIVE"])
  .catch(error => { console.error(error); process.exitCode = 1; });
