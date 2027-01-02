$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$version = ((Get-Content config.yaml | Select-String '^version:').Line.Split('"'))[1]
$image = "infra-mcp:$version"
docker build --platform linux/amd64 -t $image .
if ($LASTEXITCODE) {throw 'Build failed'}
@"
FROM $image
RUN pip install --no-cache-dir pytest pyyaml
"@ | docker build -t "infra-test:$version" -
if ($LASTEXITCODE) {throw 'Test dependencies failed'}
docker run --rm --network none --tmpfs /data --mount "type=bind,source=$PSScriptRoot,target=/src,readonly" -w /app "infra-test:$version" sh -ec 'cp -r /src/tests /src/config.yaml /src/ssh-guard.sh .; python -m pytest -q; python /src/smoke.py'
if ($LASTEXITCODE) {throw 'Container checks failed'}
