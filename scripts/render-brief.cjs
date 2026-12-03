const { renderGuides } = require("./render-system-guide.cjs");

renderGuides(["ONE_PAGE_BRIEF"])
  .catch(error => { console.error(error); process.exitCode = 1; });
