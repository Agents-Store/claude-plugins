const { Command, Option } = require('commander');

const program = new Command();
program
  .option('-c, --config <file>', 'config file')
  .option('-v, --verbose', 'verbose output')
  .requiredOption('--target <name>', 'the target');
program
  .command('serve')
  .option('-p, --port <number>', 'port to listen on')
  .addOption(new Option('--tls-cert <path>', 'path to the certificate'));
const spelled = '--from-variable';
program.option(spelled, 'a name held in a variable');
