# The gate as one install: the program, the ffmpeg it calls, and its systemd unit.
{ lib, python3Packages, ffmpeg-headless }:

python3Packages.buildPythonApplication {
  pname = "tsumgi-gate";
  version = "0.1.0";
  pyproject = true;
  src = lib.fileset.toSource {
    root = ../gate;
    fileset = lib.fileset.unions [
      (lib.fileset.fileFilter (f: !(f.hasExt "pyc")) ../gate/tsumgi_gate)
      ../gate/pyproject.toml
      ../gate/README.md
      ../gate/systemd/tsumgi-gate.service
    ];
  };
  build-system = [ python3Packages.hatchling ];
  dependencies = with python3Packages; [ httpx python-multipart starlette uvicorn ];
  makeWrapperArgs = [ "--prefix PATH : ${lib.makeBinPath [ ffmpeg-headless ]}" ];
  postInstall = ''
    install -Dm644 systemd/tsumgi-gate.service -t $out/lib/systemd/system
  '';
  pythonImportsCheck = [ "tsumgi_gate.__main__" ];
  doCheck = false; # the tests need llama-swap and run in CI

  meta = {
    description = "One address, one usage record and one status page in front of llama-swap machines";
    homepage = "https://github.com/upiscium/TSUMGI";
    license = lib.licenses.bsd3;
    mainProgram = "tsumgi-gate";
    platforms = lib.platforms.linux;
  };
}
