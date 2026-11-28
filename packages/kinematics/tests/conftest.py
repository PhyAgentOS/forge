"""Self-contained URDF fixtures for the public forge_kinematics API."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from forge_kinematics import RobotModel


TEST_ROBOT_URDF = textwrap.dedent(
    """\
    <?xml version="1.0"?>
    <robot name="kinematics_contract_robot">
      <link name="world"/>
      <link name="base"/>
      <joint name="world_to_base" type="fixed">
        <parent link="world"/>
        <child link="base"/>
        <origin xyz="3 -2 1" rpy="0 0 0.6"/>
      </joint>

      <link name="shoulder_link"/>
      <joint name="shoulder" type="revolute">
        <parent link="base"/>
        <child link="shoulder_link"/>
        <origin xyz="0.5 -0.2 0.3" rpy="0 0 0"/>
        <axis xyz="0 0 1"/>
        <limit lower="-2.0" upper="2.0" effort="10" velocity="5"/>
      </joint>

      <link name="slider_link"/>
      <joint name="extension" type="prismatic">
        <parent link="shoulder_link"/>
        <child link="slider_link"/>
        <origin xyz="0.8 0 0" rpy="0 0 0"/>
        <axis xyz="1 0 0"/>
        <limit lower="0.0" upper="0.5" effort="10" velocity="1"/>
      </joint>

      <link name="tool"/>
      <joint name="tool_fixed" type="fixed">
        <parent link="slider_link"/>
        <child link="tool"/>
        <origin xyz="0.2 0 0.1" rpy="0 0 0"/>
      </joint>

      <link name="spin_link"/>
      <joint name="spin" type="continuous">
        <parent link="base"/>
        <child link="spin_link"/>
        <origin xyz="0 0 0.2" rpy="0 0 0"/>
        <axis xyz="0 0 1"/>
      </joint>
      <link name="spin_tip"/>
      <joint name="spin_tip_fixed" type="fixed">
        <parent link="spin_link"/>
        <child link="spin_tip"/>
        <origin xyz="0.4 0 0" rpy="0 0 0"/>
      </joint>

      <link name="side_link"/>
      <joint name="side_joint" type="revolute">
        <parent link="base"/>
        <child link="side_link"/>
        <origin xyz="0 0.7 0" rpy="0 0 0"/>
        <axis xyz="0 1 0"/>
        <limit lower="-1" upper="1" effort="1" velocity="1"/>
      </joint>

      <link name="mimic_link"/>
      <joint name="mimic_joint" type="revolute">
        <parent link="base"/>
        <child link="mimic_link"/>
        <origin xyz="0 -0.7 0" rpy="0 0 0"/>
        <axis xyz="0 0 1"/>
        <limit lower="-2" upper="2" effort="1" velocity="1"/>
        <mimic joint="shoulder" multiplier="1" offset="0"/>
      </joint>
      <link name="mimic_tip"/>
      <joint name="mimic_tip_fixed" type="fixed">
        <parent link="mimic_link"/>
        <child link="mimic_tip"/>
        <origin xyz="0.2 0 0" rpy="0 0 0"/>
      </joint>
    </robot>
    """
)


@pytest.fixture()
def urdf_path(tmp_path: Path) -> Path:
    path = tmp_path / "kinematics_contract_robot.urdf"
    path.write_text(TEST_ROBOT_URDF, encoding="utf-8")
    return path


@pytest.fixture()
def robot_model(urdf_path: Path) -> RobotModel:
    return RobotModel.from_urdf(str(urdf_path))


@pytest.fixture()
def rp_group(robot_model: RobotModel):
    return robot_model.create_group(
        name="rp",
        joint_names=["shoulder", "extension"],
        base_frame="base",
        tip_frames=("tool",),
    )


SIX_DOF_ARM_URDF = '<?xml version="1.0"?>\n<robot name="six_dof_test_arm">\n  <link name="arm_base">\n    </link>\n  <link name="link1">\n    </link>\n  <joint name="joint1" type="revolute">\n    <origin xyz="0 0 0.123" rpy="0 0 -1.5708005694" />\n    <parent link="arm_base" />\n    <child link="link1" />\n    <axis xyz="0 0 1" />\n    <limit lower="-2.6179" upper="2.6179" effort="100" velocity="3" />\n  </joint>\n  <link name="link2">\n    </link>\n  <joint name="joint2" type="revolute">\n    <origin xyz="0 0 0" rpy="1.5708003268 0 -1.5708003268" />\n    <parent link="link1" />\n    <child link="link2" />\n    <axis xyz="0 0 1" />\n    <limit lower="0.0" upper="3.14" effort="100" velocity="3" />\n  </joint>\n  <link name="link3">\n    </link>\n  <joint name="joint3" type="revolute">\n    <origin xyz="0.28358 0.028726 0" rpy="0 0 0.1009501011" />\n    <parent link="link2" />\n    <child link="link3" />\n    <axis xyz="0 0 1" />\n    <limit lower="-2.967" upper="0.0" effort="100" velocity="3" />\n  </joint>\n  <link name="link4">\n    </link>\n  <joint name="joint4" type="revolute">\n    <origin xyz="-0.24221 0.068514 0" rpy="-1.5707994075 0.0000007137 1.382599809" />\n    <parent link="link3" />\n    <child link="link4" />\n    <axis xyz="0 0 1" />\n    <limit lower="-1.745" upper="1.745" effort="100" velocity="3" />\n  </joint>\n  <link name="link5">\n    </link>\n  <joint name="joint5" type="revolute">\n    <origin xyz="0 0 0" rpy="1.5708005694 0 0" />\n    <parent link="link4" />\n    <child link="link5" />\n    <axis xyz="0 0 1" />\n    <limit lower="-1.22173" upper="1.22173" effort="100" velocity="3" />\n  </joint>\n  <link name="link6">\n    </link>\n  <joint name="joint6" type="revolute">\n    <origin xyz="0 0.091 0.0014165" rpy="1.5707920842 0 -3.1415926536" />\n    <parent link="link5" />\n    <child link="link6" />\n    <axis xyz="0 0 1" />\n    <limit lower="-2.09439" upper="2.09439" effort="100" velocity="3" />\n  </joint>\n  <link name="link7">\n    </link>\n  <joint name="joint7" type="prismatic">\n    <origin xyz="0 0 0.13503" rpy="1.5708005694 0 3.1415926" />\n    <parent link="link6" />\n    <child link="link7" />\n    <axis xyz="0 0 -1" />\n    <limit lower="0" upper="0.0525" effort="100" velocity="1" />\n  </joint>\n  <link name="link8">\n    </link>\n  <joint name="joint8" type="prismatic">\n    <origin xyz="0 0 0.13503" rpy="-1.5708005694 0 3.1415926" />\n    <parent link="link6" />\n    <child link="link8" />\n    <axis xyz="0 0 1" />\n    <limit lower="-0.0525" upper="0" effort="100" velocity="1" />\n    <mimic joint="joint7" multiplier="-1" offset="0" />\n  </joint>\n  <link name="tcp" />\n  <joint name="tcp_joint" type="fixed">\n    <origin xyz="0 0 0.13503" rpy="0 0 0" />\n    <parent link="link6" />\n    <child link="tcp" />\n  </joint>\n</robot>'


@pytest.fixture(scope="session")
def six_dof_model(tmp_path_factory: pytest.TempPathFactory) -> RobotModel:
    path = tmp_path_factory.mktemp("six_dof") / "six_dof_arm.urdf"
    path.write_text(SIX_DOF_ARM_URDF, encoding="utf-8")
    return RobotModel.from_urdf(path)


@pytest.fixture(scope="session")
def six_dof_group(six_dof_model: RobotModel):
    return six_dof_model.create_group(
        name="arm",
        joint_names=("joint1", "joint2", "joint3", "joint4", "joint5", "joint6"),
        base_frame="arm_base",
        tip_frames=("tcp",),
    )
