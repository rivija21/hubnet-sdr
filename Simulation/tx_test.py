import socket
import time

# Configuration matching your GRC Network Socket PDU block
UDP_IP = "127.0.0.1"
UDP_PORT = 52001
NUM_PACKETS = 50
DELAY_SEC = 0.1  # 100ms delay to keep the hardware buffers happy

def main():
    print(f"Targeting GNU Radio socket at {UDP_IP}:{UDP_PORT}...")
    
    # Initialize UDP socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    
    try:
        for i in range(1, NUM_PACKETS + 1):
            # Create a sequenced payload to easily track drops
            payload = f"LabTest_Msg_{i:03d}"
            
            # Transmit the packet
            sock.sendto(payload.encode('utf-8'), (UDP_IP, UDP_PORT))
            print(f"Sent: {payload}")
            
            # Pause to prevent overloading the BladeRF TX buffer
            time.sleep(DELAY_SEC)
            
        print("\nTransmission burst complete.")
        
    except KeyboardInterrupt:
        print("\nTest aborted by user.")
    finally:
        sock.close()

if __name__ == "__main__":
    main()
