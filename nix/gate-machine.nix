# What a GPU machine behind the gate needs besides its engines: llama-swap at the version the tests
# use, the file that turns two Python libraries into servers, tsumgi-model, and the systemd unit.
{ runCommand, llama-swap, tsumgi-gate }:

runCommand "tsumgi-machine-${llama-swap.version}" { } ''
  install -Dm644 ${../gate/engines/serve.py} $out/lib/tsumgi/serve.py
  install -Dm644 ${../gate/systemd/tsumgi-machine.service} $out/lib/systemd/system/tsumgi-machine.service
  mkdir $out/bin
  ln -s ${llama-swap}/bin/llama-swap $out/bin/llama-swap
  ln -s ${tsumgi-gate}/bin/tsumgi-model $out/bin/tsumgi-model
''
