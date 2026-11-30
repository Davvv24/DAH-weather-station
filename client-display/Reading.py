from urllib.request import urlopen as uo
from http.client import HTTPException
import time
from datetime import datetime
from threading import Event, Lock, Thread
import board
import busio
import adafruit_character_lcd.character_lcd_rgb_i2c as character_lcd
from matplotlib import pyplot as plt

class Reading(object):
	"""Reading class
	A reading class designed to handle sensor data acquisition.
	"""
	# hardcoded corrections from calibration
	TEMP_CORR = 1.263
	TEMP_CORR2 = 0.769
	HUM_CORR = -2.507

	def __init__(self, url: str = "http://192.168.0.12") -> None:
		self.base_url = url
		self.history = []		# list containing sensor values over time

		# lock that stops the Reading and Display class from accessing data at the same time.
		# Slightly overkill, but it avoids edge cases where a reading is displayed while the failed
		# flag is getting updated. https://docs.python.org/3/library/threading.html
		self.history_lock = Lock()  
		self.failed = False 	# flag that lets the display know if the last reading failed

	def readValue(self, path, label, minimum, maximum, suffix="") -> float:
		"""Reads the sensor value from the server for the chosen web path and checks if the data is valid.
		minimum/maximum set the sensor range, label sets the data being gathered (eg. 'Temperature'), and 
		suffix is there for pages that display units (eg. '%')"""
		with uo(self.base_url + path, timeout=5) as response:
			if response.status != 200: # handle 503/other error codes from HTTP server
				raise ValueError(f"{path}: HTTP {response.status}")
			body = response.read().decode("utf-8").strip() # read HTML string, remove spaces

		# the data comes in the form <label>:<value><suffix>
		prefix = label + ":"
		if not body.startswith(prefix) or not body.endswith(suffix): # <- checks format matches
			raise ValueError(f"{path}: unexpected response")
		payload = body[len(prefix):] # <label>:<value><suffix> -> <value><suffix>
		
		# conversion and error handling
		if suffix:
			payload = payload[:-len(suffix)] # string value
		try:
			value = float(payload)
		except ValueError as error:
			raise ValueError(f"{path}: invalid number") from error
		if not minimum <= value <= maximum: # range check
			raise ValueError(f"{path}: reading outside sensor range")
		return value

	def getTemp(self) -> float:
		"""Grabs the DHT22 temperature in Celsius from -40 to 176"""
		corr = self.TEMP_CORR
		fahrenheit = self.readValue("/temp", "Temperature", -40.0 + corr, 176.0 - corr)
		return (fahrenheit - 32.0) * (5.0 / 9.0) + corr # <- fahrenheit to celsius conversion

	def getTemp2(self) -> float:
		"""Grabs the DS18B20 temperature in Celsius from -55 to 125"""
		corr = self.TEMP_CORR2
		return self.readValue("/temp2", "Temperature 2", -55.0 + corr, 125.0 - corr) + corr

	def getHumidity(self) -> float:
		"""Grabs the DHT22 humidity as a percentage from 0 to 100"""
		corr = self.HUM_CORR
		return self.readValue("/humidity", "Humidity", 0.0 + corr, 100.0 - corr, "%") + corr
	
	def fetchSample(self) -> tuple:
		"""Grabs the datetime, the temperature for both sensors, and the humidity sequentially"""
		temp = self.getTemp()
		temp2 = self.getTemp2()
		humidity = self.getHumidity()
		return datetime.now(), temp, temp2, humidity

	
	def getSamples(self, stop: Event) -> None:
		"""Get all data samples across sensors"""
		while not stop.is_set(): # check the parallel thread is still running
			try:
				sample = self.fetchSample()
				if stop.is_set():
					return
				timestamp, temp, temp2, humidity = sample
				with open("../data/readings.csv", mode="a") as csv_file:
					csv_file.write(f"{timestamp:%H:%M:%S},{temp:.1f},{temp2:.2f},{humidity:.2f}%\n")
			except (OSError, HTTPException, ValueError) as error: # handle errors
				with self.history_lock:
					self.failed = True
				print("Reading failed:", error)
			else:
				with self.history_lock:
					self.history.append(sample) # store last samples
					self.failed = False
			stop.wait(1) # wait 1 second before gathering data again

class Display(object):
	"""Display class
	A display class designed to interact and display data on a 16x2 Adafruit backlit 
	character display
	"""
	
	def __init__(self, reading: Reading) -> None:
		self.sensor = reading
		lcd_columns = 16
		lcd_rows = 2
		i2c = busio.I2C(board.SCL, board.SDA)
		self.lcd = character_lcd.Character_LCD_RGB_I2C(i2c, lcd_columns, lcd_rows)
		self.figure = None
		self.up_pressed = False
		self.last_message = ""
	
	
	def refresh(self) -> None:
		"""Display refresh procedure. Call it in a loop to refresh the screen constantly, displaying the 
		time, temperature readings, humidity, and reading status"""
		with self.sensor.history_lock:
			sample = self.sensor.history[-1] if self.sensor.history else None
			failed = self.sensor.failed

		clock = datetime.now().strftime("%H:%M:%S") # format into hours, minutes, and seconds
		print(f"Time: {clock}")
		if sample is None: 	# display error handling in case of invalid samples
			top = "No valid data" if failed else "Waiting for data"
			bottom = clock
			print(f"{top}")
		else: 				# create the message for the LCD screen enforcing the 16x2 layout character grid
			_, temp, temp2, humidity = sample
			top = f"{temp:.1f}C {temp2:.2f}C"
			humidity_text = f"{humidity:.2f}%"
			gap = ("*" if failed else " ").rjust(8 - len(humidity_text)) # show * for failed connections/readings
			bottom = f"{humidity_text}{gap}{clock}"
			print(f"Temperatures: {temp:.1f}C {temp2:.2f}C")
			print(f"Humidity: {humidity:.2f}")

		# update and display screen message
		message = f"{top:<16}\n{bottom:<16}"
		if message != self.last_message:
			if sample is not None:
				temp = round(temp, 1)
				self.lcd.color = [1 + (temp > 20), 0, 1 + (temp < 25)] # blue/red backlight warning for cold/hot temperatures
			self.lcd.message = message
			self.last_message = message

		if self.figure is not None:
			self.updatePlot()

	
	def openPlot(self) -> None:
		"""Opens a live plot with two y axis for humidity and temperature and any reading up to now"""
		self.figure, (temperature_axis, humidity_axis) = plt.subplots(2, 1, sharex=True)
		dht_line, = temperature_axis.plot([], [], marker=".", label="DHT22")
		ds_line, = temperature_axis.plot([], [], marker=".", label="DS18B20")
		humidity_line, = humidity_axis.plot([], [], marker=".")
		self.plot_lines = dht_line, ds_line, humidity_line
		temperature_axis.set_ylabel("Temperature (C)")
		temperature_axis.legend()
		humidity_axis.set_ylabel("Humidity (%)")
		humidity_axis.set_xlabel("Elapsed time (s)")
		self.figure.tight_layout()
		self.plot_count = 0 # counter for the number of times plotting took place
		self.updatePlot() # update with sensor data on open
		plt.show(block=False)
	
	def updatePlot(self) -> None:
		"""Updates the live plot in the MatplotLib window with the most recent data any time it is called"""
		with self.sensor.history_lock:
			if self.plot_count == len(self.sensor.history): # avoid updating with existing data
				return
			history = self.sensor.history.copy()
		self.plot_count = len(history)
		times, temp, temp2, humidity = zip(*history)
		elapsed = [(timestamp - times[0]).total_seconds() for timestamp in times] # elapsed 
		# set data
		self.plot_lines[0].set_data(elapsed, temp)
		self.plot_lines[1].set_data(elapsed, temp2)
		self.plot_lines[2].set_data(elapsed, humidity)
		for axis in self.figure.axes: # automatic rescale for temperature and humidity
			axis.relim()
			axis.autoscale_view()
		self.figure.canvas.draw_idle()

	def checkButtons(self) -> None:
		"""Checks the buttons on the character lcd display and opens/closes the plot accordingly
		depending on whether or not it's already open"""
		if self.figure is not None and not plt.fignum_exists(self.figure.number):
			self.figure = None
		up = self.lcd.up_button			
		if self.lcd.down_button:									# 'down' closes plot
			if self.figure is not None:
				plt.close(self.figure)
				self.figure = None
		elif up and not self.up_pressed and self.figure is None:	# 'up' opens plot
			self.openPlot()
		self.up_pressed = up


if __name__ == "__main__":
	room = Reading()
	screen = Display(room)
	stop = Event()

	# create a thread object that handles the acquisition in parallel to the displaying, with 
	# a stop event that allows it to end.
	worker = Thread(target=room.getSamples, args=(stop,)) 
	worker.start()

	try:
		# check button input and refresh the LCD screen while the thread is on
		while worker.is_alive():
			screen.checkButtons()
			screen.refresh()
			if screen.figure is None:
				time.sleep(0.05)
			else:
				plt.pause(0.05)
	except KeyboardInterrupt: # <- accepts ctrl + c
		pass
	finally:
		# tell the acquisition thread to stop then wait for it to finish
		stop.set() 
		worker.join()
