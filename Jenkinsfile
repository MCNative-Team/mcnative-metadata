pipeline {
	agent {
		label 'judgecore'
	}
	options {
		disableConcurrentBuilds()
		buildDiscarder(logRotator(numToKeepStr: '30', artifactNumToKeepStr: '5'))
		timeout(time: 12, unit: 'HOURS')
	}
	triggers {
		cron('H 3 * * *')
	}
	parameters {
		string(
			name: 'VERSIONS',
			defaultValue: '',
			description: 'Minecraft versions to cover, space separated. Empty walks every release from the newest down to MIN_VERSION, plus everything already in versions/'
		)
		string(
			name: 'MODPACK',
			defaultValue: '',
			description: 'Fabric modpacks to cover, space separated: Modrinth pages or https links to an .mrpack. Without VERSIONS the build covers only these'
		)
		string(
			name: 'MIN_VERSION',
			defaultValue: '26.4',
			description: 'Oldest release to walk to. Needs 1.20 or newer'
		)
		string(
			name: 'MODS',
			defaultValue: '25',
			description: 'How many of the most downloaded Fabric mods to cover per version'
		)
		string(
			name: 'JOBS',
			defaultValue: '4',
			description: 'Minecraft clients to run at once, about 4 GB of memory each'
		)
		string(
			name: 'BUDGET_MINUTES',
			defaultValue: '360',
			description: 'Start nothing new after this long. The next build continues where this one stopped'
		)
		booleanParam(
			name: 'RETRY_FAILED',
			defaultValue: false,
			description: 'Launch mods again that failed in an earlier build. A new mod version is always tried'
		)
		booleanParam(
			name: 'FORCE',
			defaultValue: false,
			description: 'Record everything again, even if it is up to date. Set VERSIONS or MODPACK to limit it. The next build does not continue where a forced one stopped'
		)
		booleanParam(
			name: 'PUBLISH',
			defaultValue: true,
			description: 'Push to the metadata/auto branch and open a pull request'
		)
	}
	environment {
		GRAALVM_RELEASE = '25i7-25.0.5.1-ea.02'
		GRAALVM_HOME = "${env.WORKSPACE}/graalvm-metaspace/${GRAALVM_RELEASE}"
		JUDGELIB_URL = 'https://raw.githubusercontent.com/MCNative-Team/MCNativeBuilder/e31bcc5ca5bf92bcd3d28da875373708189b42b6/libs/judgelib-0.1.0.jar'
		JUDGELIB_SHA256 = 'f29bb4dd6d99f729102b5c6e1d3802fe466fae21140095dbbb95687486acf92a'
		REPO = 'MCNative-Team/mcnative-metadata'
		BASE = 'main'
		BRANCH = 'metadata/auto'
		// The first build after a parameter is added does not get it as a shell variable, but params has its default.
		MIN_VERSION = "${params.MIN_VERSION}"
		MODPACK = "${params.MODPACK}"
		MODS = "${params.MODS}"
		JOBS = "${params.JOBS}"
		BUDGET_MINUTES = "${params.BUDGET_MINUTES}"
		RETRY_FAILED = "${params.RETRY_FAILED}"
	}

	stages {
		stage('Checkout') {
			steps {
				checkout scm
				// Continue on an unmerged pull request, otherwise every build would record the same things again.
				sh '''
					set -eu
					git config user.name "metadata-ci"
					git config user.email "metadata-ci@localhost"
					url="https://github.com/$REPO.git"
					git fetch --no-tags "$url" "+refs/heads/$BASE:refs/remotes/publish/base"
					git checkout -B "$BRANCH" refs/remotes/publish/base
					if git fetch --no-tags "$url" "+refs/heads/$BRANCH:refs/remotes/publish/auto"; then
						git checkout -B "$BRANCH" refs/remotes/publish/auto
						if ! git merge --no-edit refs/remotes/publish/base; then
							echo "$BRANCH conflicts with $BASE, starting over from $BASE"
							git merge --abort
							git reset --hard refs/remotes/publish/base
						fi
					fi
				'''
			}
		}
		stage('Setup Environment') {
			steps {
				sh '''
					set -eu
					for tool in Xvfb xvfb-run xauth glxinfo xdotool import python3 curl; do
						command -v "$tool" >/dev/null || { echo "Missing $tool. Needed: xvfb xauth mesa-utils xdotool imagemagick python3 curl and Mesa's software OpenGL" >&2; exit 1; }
					done
					# Without GLX the game hangs until the timeout instead of exiting. Same settings as in generate.py.
					if ! xvfb-run -a -s "-screen 0 1280x720x24 -nolisten tcp" env LIBGL_ALWAYS_SOFTWARE=1 __GLX_VENDOR_LIBRARY_NAME=mesa glxinfo -B; then
						echo "No software OpenGL in Xvfb. On Debian and Ubuntu: apt install libgl1 libglx-mesa0 libgl1-mesa-dri" >&2
						exit 1
					fi

					if [ ! -x "$GRAALVM_HOME/bin/java" ]; then
						rm -rf graalvm-metaspace graalvm-metaspace.tar.gz
						mkdir graalvm-metaspace
						curl -fL --retry 3 -o graalvm-metaspace.tar.gz "https://github.com/graalvm/oracle-graalvm-ea-builds/releases/download/jdk-$GRAALVM_RELEASE/graalvm-jdk-${GRAALVM_RELEASE}_linux-x64_bin.tar.gz"
						tar -xf graalvm-metaspace.tar.gz -C graalvm-metaspace
						rm graalvm-metaspace.tar.gz
						ln -s "$(echo "$WORKSPACE"/graalvm-metaspace/graalvm-*)" "$GRAALVM_HOME"
					fi
					test -f "$GRAALVM_HOME/lib/libnative-image-agent.so"

					mkdir -p work
					if ! echo "$JUDGELIB_SHA256  work/judgelib.jar" | sha256sum -c --status 2>/dev/null; then
						curl -fL --retry 3 -o work/judgelib.jar "$JUDGELIB_URL"
						echo "$JUDGELIB_SHA256  work/judgelib.jar" | sha256sum -c
					fi
				'''
			}
		}
		stage('Generate') {
			steps {
				// A version that fails turns the build unstable, and the finished ones are still published.
				catchError(buildResult: 'UNSTABLE', stageResult: 'UNSTABLE') {
					sh '''
						set -eu
						rm -f work/report.md
						retry=
						if [ "$RETRY_FAILED" = "true" ]; then retry=--retry-failed; fi
						force=
						if [ "${FORCE:-}" = "true" ]; then force=--force; fi
						set -f
						set --
						for pack in ${MODPACK:-}; do set -- "$@" --modpack "$pack"; done
						# VERSIONS is a list, so it is split on purpose. It can be unset when empty.
						python3 ci/generate.py --graalvm "$GRAALVM_HOME" --judgelib work/judgelib.jar --work work \
							--min-version "$MIN_VERSION" --mods "$MODS" --jobs "$JOBS" --budget-minutes "$BUDGET_MINUTES" \
							--report work/report.md --commit $retry $force "$@" -- ${VERSIONS:-}
					'''
				}
			}
		}
		stage('Publish') {
			when {
				expression { params.PUBLISH }
			}
			steps {
				withCredentials([usernamePassword(credentialsId: 'mcnative-metadata-github', usernameVariable: 'GH_USER', passwordVariable: 'GH_TOKEN')]) {
					sh 'ci/publish.sh'
				}
			}
		}
	}
	post {
		always {
			archiveArtifacts artifacts: 'work/report.md, work/runs/**/*.log, work/runs/**/screen.png, versions/**/*.json', allowEmptyArchive: true
		}
	}
}
