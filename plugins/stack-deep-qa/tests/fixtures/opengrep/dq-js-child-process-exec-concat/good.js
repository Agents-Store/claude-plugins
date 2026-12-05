const child_process = require("child_process");
const dir = "demo";
child_process.execFile("ls", [dir], () => {});
