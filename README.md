# mcnative-metadata

GraalVM reachability metadata for Minecraft clients, one file per version:

    versions/<version>/reachability-metadata.json   what native-image and MCNativeLauncher read
    versions/<version>/sources.json                 which mods and versions CI has covered, and which define classes at run time (not read by the launcher)

Entries without a `condition` are vanilla. Entries that only Fabric or a mod needs carry
`"condition": {"typeReached": "<class>"}`, where the class is `net.fabricmc.loader.impl.FabricLoaderImpl` or an
entrypoint or mixin plugin of the mod, so they do nothing in a build without it.

## CI

`Jenkinsfile` runs nightly. It walks every release from the newest down to `MIN_VERSION`, plus every version that is
already in `versions/`, takes the most downloaded Fabric mods of each from Modrinth, and records what `sources.json`
does not list yet. The result goes to the `metadata/auto` branch and a pull request.

For each version `ci/generate.py` launches the client through JudgeLib, on a virtual display and with the tracing agent:

1. vanilla, in a singleplayer world with OpenGL and on a local offline-mode server with Vulkan
2. Fabric without mods, which leaves what vanilla does not need
3. Fabric with one mod and its required dependencies, for every mod, which leaves what that mod needs

CI plays without a Minecraft account, so some vanilla code never runs: parsing login, skin and privilege responses,
and packet encryption. To cover that, authlib's request and response classes are taken
from its jar, and a version that is new here starts with the vanilla entries of the closest version that exists,
minus the classes that are gone (`carried_from` in `sources.json`).

The walkthrough opens the usual screens, then teleports to the End and steps the dragon through all of its phases, which
the game creates through reflection.

A run only counts if the client gets into a world, survives the walkthrough and shuts down cleanly. CI only adds to the
metadata files, so entries recorded by hand stay.

### Classes defined at run time

A closed-world image cannot run code that a mod generates while the game runs, and metadata cannot change that. CI
records which mods do it under `runtime_classes` in `sources.json`:

- `callers`: classes in the jar, or in a jar inside it, that call `defineClass` or a relative of it. This also covers mods
  that failed to launch.
- `generated`: classes the JVM reported as defined at run time during the walkthrough, minus those of Minecraft, Fabric
  and the mod's dependencies. A `*` stands for a number or hash that can differ between runs. Only names are kept,
  never the bytecode.

`ci/runtime-classes.json` lists what the toolchain already handles, and by what. `callers` are class names, `generated`
are regular expressions. Everything else is a `WARNING` in the log, and appears in the pull request when it is new.
After adding support for a generator to MCNativeTools, add it there. A caller may be a library function that the game
never uses, so a warning is a reason to look, not proof of a crash.

### Setup

- An agent labelled `judgecore`, Linux x86-64, with `Xvfb`, `xdotool`, ImageMagick, Python 3.9+, curl and Mesa's
  software renderers (on Debian: `xvfb xauth mesa-utils xdotool imagemagick python3 curl libgl1 libglx-mesa0 libgl1-mesa-dri mesa-vulkan-drivers`), and about
  4 GB of memory per job. Without a Vulkan driver the game falls back to OpenGL and the log says what is missing.
- A username/password credential `mcnative-metadata-github` whose password is a GitHub token with write access to
  contents and pull requests of this repository.
- CI starts a Minecraft server with `eula=true`, so whoever runs it accepts the
  [Minecraft EULA](https://aka.ms/MinecraftEULA).

`ci/mods.json` lists Modrinth slugs to always `include` or to `exclude`. `conditions` maps a slug to the class to
use as its condition, for mods where CI finds none. `requires` maps a slug to the mods it does not start without,
for mods that do not declare them. `compatible` maps a Minecraft version to others whose mods also
run on it, best first. A mod without a build for the version itself is then taken from those, and CI overrides the
Minecraft version its `fabric.mod.json` asks for. `sources.json` says so in `built_for`, and `status` whether it worked.

### Modpacks

Set `MODPACK` when starting a build, or list packs under `modpacks` in `ci/mods.json` to have the nightly build follow
them. A pack is a Modrinth page (`https://modrinth.com/modpack/<slug>`, optionally with `/version/<version>`) or an https
link to an `.mrpack`. By hand, `--modpack` also takes a file. Only Fabric packs work.

CI uses the exact mods and configs of the pack, including those in its `overrides`, except for `options.txt` and `saves`:

1. The whole pack is launched once, with 5 GB of heap. This finds what only happens when the mods meet.
2. Every mod is launched on its own with the mods it depends on, unless that version is already covered.
   Mods without a class to use as the condition only take part in the first launch (`modpack only` in `sources.json`).

What only the whole pack needs gets the condition of the mod whose jar has the class or resource, or that of Fabric
Loader if it is in none or in several. `sources.json` tracks packs under `modpacks`, apart from the newest versions in
`mods`. A large pack can take longer than `BUDGET_MINUTES`; start the build with the same `MODPACK` again to continue.

### Running it by hand

    python3 ci/generate.py --graalvm <graalvm> --judgelib <judgelib.jar> 26.4.1
    python3 ci/generate.py --graalvm <graalvm> --judgelib <judgelib.jar> --modpack <link or file>
    python3 ci/generate.py --graalvm <graalvm> --judgelib <judgelib.jar> --plan     # only list what is new

The JudgeLib jar is the one the `Jenkinsfile` downloads. `ci/Launch.java` is written against its API.

### Limits

- Minecraft 1.20 and newer: older clients cannot join a world from the command line.
- A `typeReached` entry only works after that class is initialized. What a mod's mixins need before its entrypoint runs
  is recorded, but not available yet at that point.
- The agent only sees what happens during the walkthrough. Code paths beyond it still need a recording by hand.
- It runs on Linux, so classes only used on Windows or macOS are not recorded.
