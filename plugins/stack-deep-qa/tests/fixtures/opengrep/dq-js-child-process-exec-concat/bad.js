const child_process = require("child_process");
const dir = "demo";
child_process.exec("ls " + dir, () => {});
child_process.exec(`ls ${dir}`, () => {});
