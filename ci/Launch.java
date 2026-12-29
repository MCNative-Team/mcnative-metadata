import org.angelauramc.judgelib.JudgeLibAPI;
import org.angelauramc.judgelib.installer.DownloadTracker;
import org.angelauramc.judgelib.installer.JudgeLibVersion;
import org.angelauramc.judgelib.installer.LoaderType;
import org.angelauramc.judgelib.instance.Instance;
import org.angelauramc.judgelib.instance.InstanceFormat;
import org.angelauramc.judgelib.instance.InstanceManager;
import org.angelauramc.judgelib.launcher.Platform;
import org.angelauramc.judgelib.util.json.JudgeLibAccount;
import org.angelauramc.judgelib.util.json.MinecraftVersion;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;

/**
 * Installs and launches a Minecraft client through JudgeLib with the native-image tracing agent attached.
 *
 * <pre>
 * java -cp judgelib.jar Launch.java install VANILLA|FABRIC mcVersion cacheDir instanceDir graalvmHome
 * java -cp judgelib.jar Launch.java launch  VANILLA|FABRIC mcVersion cacheDir instanceDir graalvmHome agentOutputDir [game args...]
 * </pre>
 *
 * The game is a child of this process, so generate.py stops it by signalling that child and this process then
 * returns its exit code.
 */
public class Launch {
    public static void main(String[] args) throws Exception {
        String command = args[0];
        LoaderType loader = LoaderType.valueOf(args[1]);
        String mcVersion = args[2];
        Path cache = Path.of(args[3]).toAbsolutePath();
        Path instanceDir = Path.of(args[4]).toAbsolutePath();
        String graalvm = Path.of(args[5]).toAbsolutePath().toString();

        if (command.equals("install")) {
            // Files that already match their checksum are not downloaded again, so this is cheap to repeat.
            Path assets = Files.createDirectories(cache.resolve("assets"));
            Path libraries = Files.createDirectories(cache.resolve("libraries"));
            MinecraftVersion version = loader.getMetadata().getMinecraftVersion(mcVersion, null);
            if (version == null)
                throw new IllegalArgumentException("No " + loader + " build for Minecraft " + mcVersion);
            JudgeLibVersion installed = JudgeLibAPI.installVersion(version, assets, libraries, new DownloadTracker());
            Instance instance = JudgeLibAPI.createInstance("ci", InstanceFormat.HOTSPOT_JVM, installed,
                    instanceDir.toString(), assets.toString(), graalvm + "/bin/java", null);
            InstanceManager.saveInstance(instance);
            System.exit(0);
        }

        Instance[] instances = JudgeLibAPI.getInstances(instanceDir);
        if (instances.length != 1)
            throw new IllegalStateException("Expected one instance in " + instanceDir + ", found " + instances.length);

        // Offline account: joining a singleplayer world or an offline-mode server needs no real session.
        JudgeLibAccount account = new JudgeLibAccount("MetadataCI", "00000000-0000-3000-8000-000000000001", "0", "0", "");
        String[] jvmArgs = {
                "-agentlib:native-image-agent=config-output-dir=" + Path.of(args[6]).toAbsolutePath(),
                "-Xlog:class+load=info:file=" + Path.of(args[6]).toAbsolutePath().resolveSibling("classes.txt") + "::filesize=0",
                "-Dfabric.noGui=true",
                "-Xmx" + System.getProperty("heap", "3G"),
                // The game skips software Vulkan drivers without this, and CI has no other.
                "-Drenderpearl.vulkan.allowcpudevice=true",
        };
        // Nothing is in here, which makes LWJGL fall back to the natives on the classpath.
        Path natives = Files.createDirectories(instanceDir.resolve("natives"));
        String[] gameArgs = Arrays.copyOfRange(args, 7, args.length);
        System.exit(JudgeLibAPI.launchInstance(instances[0], account, Platform.JRE, gameArgs, jvmArgs,
                natives.toString(), "libGL.so.1"));
    }
}
