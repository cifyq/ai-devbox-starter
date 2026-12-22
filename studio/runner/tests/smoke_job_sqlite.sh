#!/bin/sh
set -eu

image=${1:?Usage: sh smoke_job_sqlite.sh JOB_IMAGE}

docker run --rm --pull never --network none --read-only --cap-drop ALL \
    --security-opt no-new-privileges --tmpfs /tmp:rw,nosuid,nodev,exec,size=2g,mode=1777 \
    -i --entrypoint /bin/sh "$image" -eu <<'CONTAINER'
test "$(id -u)" -eq 10001
mkdir -p "$HOME"
cd "$(mktemp -d)"

cat > global.json <<'JSON'
{"sdk":{"version":"10.0.100","rollForward":"latestFeature"}}
JSON

cat > Smoke.csproj <<'XML'
<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <OutputType>Exe</OutputType>
    <TargetFramework>net10.0</TargetFramework>
  </PropertyGroup>
</Project>
XML

cat > NuGet.Config <<'XML'
<configuration><packageSources><clear /></packageSources></configuration>
XML

cat > Program.cs <<'CS'
using System;
using System.Runtime.InteropServices;

[DllImport("sqlite3")]
static extern int sqlite3_open([MarshalAs(UnmanagedType.LPUTF8Str)] string name, out IntPtr database);

[DllImport("sqlite3")]
static extern int sqlite3_close(IntPtr database);

int result = sqlite3_open(":memory:", out IntPtr database);
if (result == 0)
    result = sqlite3_close(database);
Console.WriteLine($"SQLite in-memory open and close returned {result}.");
return result;
CS

DOTNET_NOLOGO=1 dotnet run --project Smoke.csproj
CONTAINER
